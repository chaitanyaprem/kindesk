import { useEffect, useState } from 'react'
import { Loader2 } from 'lucide-react'
import type { AiServerConfig } from '../types'
import { ApiError, clearAiServer, getAiServer, saveAiServer, testAiServer } from '../lib/api'

interface Props {
  onChanged: () => void
  onCustomChange?: (custom: boolean) => void
}

function isUnencryptedRemote(address: string): boolean {
  const trimmed = address.trim()
  if (!trimmed) return false
  const candidate = /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed)
    ? trimmed
    : `http://${trimmed}`
  let parsed: URL
  try {
    parsed = new URL(candidate)
  } catch {
    return false
  }
  if (parsed.protocol !== 'http:') return false
  const host = parsed.hostname.toLowerCase()
  const bare = host.replace(/^\[|\]$/g, '')
  return !(host === 'localhost' || host.startsWith('127.') || bare === '::1')
}

export function AiServerSettings({ onChanged, onCustomChange }: Props) {
  const [url, setUrl] = useState('')
  const [model, setModel] = useState('')
  const [vision, setVision] = useState(false)
  const [custom, setCustom] = useState(false)
  const [models, setModels] = useState<string[]>([])
  const [testMessage, setTestMessage] = useState<string | null>(null)
  const [testError, setTestError] = useState<string | null>(null)
  const [modelWarning, setModelWarning] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [busy, setBusy] = useState<'load' | 'test' | 'save' | 'reset' | null>('load')

  function applyConfig(config: AiServerConfig) {
    // The default server's values are not offered as a starting point: its
    // "can read pictures" would silently carry over to a server that cannot.
    setUrl(config.custom ? config.url : '')
    setModel(config.custom ? config.model : '')
    setVision(config.custom && config.vision)
    setCustom(config.custom)
    onCustomChange?.(config.custom)
  }

  useEffect(() => {
    let cancelled = false
    getAiServer()
      .then((config) => {
        if (!cancelled) applyConfig(config)
      })
      .catch(() => undefined)
      .finally(() => {
        if (!cancelled) setBusy(null)
      })
    return () => {
      cancelled = true
    }
  }, [])

  async function runTest() {
    setBusy('test')
    setSaveError(null)
    setTestError(null)
    setTestMessage(null)
    setModelWarning(null)
    try {
      const result = await testAiServer(url)
      if (!result.ok) {
        setModels([])
        setTestError(result.error ?? 'Could not connect to that server.')
        return
      }
      const found = result.models ?? []
      setModels(found)
      setTestMessage(`Connected. Found ${found.length} model${found.length === 1 ? '' : 's'}.`)
      const entered = model.trim()
      if (entered && found.length > 0 && !found.includes(entered)) {
        setModelWarning(`This server does not list ${entered}.`)
      }
    } catch (err) {
      setModels([])
      setTestError(err instanceof ApiError ? err.message : 'Could not connect to that server.')
    } finally {
      setBusy(null)
    }
  }

  async function runSave() {
    setBusy('save')
    setSaveError(null)
    try {
      const config = await saveAiServer({ url, model, vision })
      applyConfig(config)
      onChanged()
      setTestError(null)
      setModelWarning(null)
    } catch (err) {
      setSaveError(err instanceof ApiError ? err.message : 'Could not save the AI server.')
    } finally {
      setBusy(null)
    }
  }

  async function runReset() {
    setBusy('reset')
    setSaveError(null)
    try {
      const config = await clearAiServer()
      applyConfig(config)
      onChanged()
    } catch (err) {
      setSaveError(err instanceof ApiError ? err.message : 'Could not reset the AI server.')
    } finally {
      setBusy(null)
    }
  }

  const insecure = isUnencryptedRemote(url)

  return (
    <section className="mt-6">
      <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
        AI server
      </h2>
      <p className="mt-1.5 text-xs text-ink3">
        KinDesk can use an AI server on this computer or your own network to read reports and
        answer questions. Your reports are sent to it. If it does not answer, KinDesk tries the
        other servers listed below.
      </p>
      <div className="mt-2.5 space-y-2.5">
        <div>
          <label htmlFor="ai-server-url" className="mb-1 block text-xs font-medium text-ink2">
            Address
          </label>
          <input
            id="ai-server-url"
            className="kd-input font-mono"
            placeholder="http://my-ai-server.local:11434"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={busy !== null}
          />
        </div>
        {insecure && (
          <p className="kd-badge kd-badge-warn whitespace-normal py-1.5">
            This connection is not encrypted. Reports will be readable to anyone who can watch
            your network. Use it only on a network you trust.
          </p>
        )}
        <div>
          <label htmlFor="ai-server-model" className="mb-1 block text-xs font-medium text-ink2">
            Model
          </label>
          <input
            id="ai-server-model"
            list="ai-server-model-list"
            className="kd-input font-mono"
            value={model}
            onChange={(e) => setModel(e.target.value)}
            disabled={busy !== null}
          />
          <datalist id="ai-server-model-list">
            {models.map((id) => (
              <option key={id} value={id} />
            ))}
          </datalist>
        </div>
        <label
          htmlFor="ai-server-vision"
          className="flex cursor-pointer items-start gap-2 rounded-lg border border-line bg-raised/60 px-3 py-2 text-xs text-ink2"
        >
          <input
            id="ai-server-vision"
            type="checkbox"
            className="mt-0.5"
            checked={vision}
            onChange={(e) => setVision(e.target.checked)}
            disabled={busy !== null}
          />
          <span>
            <span className="font-medium text-ink2">This model can read pictures</span>
            <span className="block text-ink3">
              Needed for photos and scanned pages. Leave it off if you are not sure.
            </span>
          </span>
        </label>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="kd-btn kd-btn-outline"
            onClick={() => void runTest()}
            disabled={busy !== null}
          >
            {busy === 'test' && <Loader2 size={14} className="animate-spin" />}
            Test connection
          </button>
          <button
            type="button"
            className="kd-btn kd-btn-primary"
            onClick={() => void runSave()}
            disabled={busy !== null}
          >
            {busy === 'save' && <Loader2 size={14} className="animate-spin" />}
            Save
          </button>
          {custom && (
            <button
              type="button"
              className="kd-btn kd-btn-ghost"
              onClick={() => void runReset()}
              disabled={busy !== null}
            >
              {busy === 'reset' && <Loader2 size={14} className="animate-spin" />}
              Use the default
            </button>
          )}
        </div>
        {testMessage && (
          <p className="kd-badge kd-badge-ok whitespace-normal py-1.5">{testMessage}</p>
        )}
        {modelWarning && (
          <p className="kd-badge kd-badge-warn whitespace-normal py-1.5">{modelWarning}</p>
        )}
        {testError && (
          <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
            {testError}
          </p>
        )}
        {saveError && (
          <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
            {saveError}
          </p>
        )}
      </div>
    </section>
  )
}
