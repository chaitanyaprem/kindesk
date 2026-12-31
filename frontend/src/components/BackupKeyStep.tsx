import { useState, type FormEvent } from 'react'
import { Check, Copy, KeyRound, Loader2 } from 'lucide-react'
import type { BackupStatus } from '../types'
import { ApiError, confirmBackupKey, createBackupKey } from '../lib/api'
import { copyText } from '../lib/format'

interface Props {
  keyState: 'none' | 'unconfirmed'
  hasDestinations?: boolean
  onStatus: (status: BackupStatus) => void
  onRefresh: () => Promise<void>
}

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

export function BackupKeyStep({ keyState, hasDestinations = false, onStatus, onRefresh }: Props) {
  const importOnly = keyState === 'none' && hasDestinations
  // The recovery key lives only in this component's memory — never in storage.
  const [generatedKey, setGeneratedKey] = useState<string | null>(null)
  const [showImport, setShowImport] = useState(false)
  const [importKey, setImportKey] = useState('')
  const [lastGroup, setLastGroup] = useState('')
  const [busy, setBusy] = useState<'generate' | 'import' | 'confirm' | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  async function makeKey() {
    setBusy('generate')
    setError(null)
    setShowImport(false)
    try {
      const result = await createBackupKey()
      if (result.recovery_key) {
        setGeneratedKey(result.recovery_key)
        setLastGroup('')
        setCopied(false)
      } else {
        await onRefresh()
      }
    } catch (err) {
      setError(messageOf(err, 'Could not create a key.'))
    } finally {
      setBusy(null)
    }
  }

  async function useExistingKey(e: FormEvent) {
    e.preventDefault()
    const value = importKey.trim()
    if (!value) return
    setBusy('import')
    setError(null)
    try {
      await createBackupKey(value)
      setImportKey('')
      await onRefresh()
    } catch (err) {
      setError(messageOf(err, 'Could not use that key.'))
    } finally {
      setBusy(null)
    }
  }

  async function confirmKey(e: FormEvent) {
    e.preventDefault()
    const value = lastGroup.trim()
    if (!value) return
    setBusy('confirm')
    setError(null)
    try {
      const status = await confirmBackupKey(value)
      setGeneratedKey(null)
      setLastGroup('')
      onStatus(status)
    } catch (err) {
      setError(messageOf(err, 'That did not match the key. Check the last 4 characters.'))
    } finally {
      setBusy(null)
    }
  }

  async function copyKey() {
    if (!generatedKey) return
    const ok = await copyText(generatedKey)
    setCopied(ok)
  }

  return (
    <section className="kd-card p-5" aria-labelledby="backup-key-heading">
      <h2 id="backup-key-heading" className="flex items-center gap-2 font-serif text-lg tracking-tight">
        <KeyRound size={18} className="text-sage" /> Step 1 · Your recovery key
      </h2>
      <p className="mt-2 text-sm text-ink2">
        Your recovery key opens your backups on any machine. Nobody can recover it if it is lost.
        Keep it somewhere other than this computer.
      </p>

      {importOnly && (
        <p role="alert" className="kd-badge kd-badge-warn mt-3 whitespace-normal py-1.5">
          A backup place is already set up on this computer, but the recovery key file is missing.
          Enter your saved recovery key to continue. Creating a new key would not open the existing
          backups.
        </p>
      )}

      {keyState === 'unconfirmed' && !generatedKey && (
        <p className="kd-badge kd-badge-warn mt-3 whitespace-normal py-1.5">
          The key was not confirmed yet. If you create a key now, a new one is made and the old one
          will not work.
        </p>
      )}

      {generatedKey ? (
        <>
          <div className="mt-3 rounded-xl border border-line bg-raised p-3">
            <p className="text-xs text-ink3">Your new recovery key</p>
            <code className="mt-1 block break-all font-mono text-base font-semibold sm:text-lg">
              {generatedKey}
            </code>
            <button
              type="button"
              className="kd-btn kd-btn-outline mt-2.5 px-3 py-1 text-xs"
              onClick={() => void copyKey()}
            >
              {copied ? <Check size={13} /> : <Copy size={13} />}
              {copied ? 'Copied' : 'Copy'}
            </button>
          </div>
          <p className="mt-2 text-xs text-ink3">
            Write it down or copy it somewhere other than this computer before you continue.
          </p>
          <form onSubmit={(e) => void confirmKey(e)} className="mt-3">
            <label htmlFor="backup-key-last" className="mb-1 block text-xs font-medium text-ink2">
              Type the last 4 characters of the key
            </label>
            <div className="flex flex-wrap gap-2">
              <input
                id="backup-key-last"
                className="kd-input max-w-40 font-mono"
                value={lastGroup}
                onChange={(e) => setLastGroup(e.target.value)}
                autoComplete="off"
                spellCheck={false}
                disabled={busy !== null}
              />
              <button
                type="submit"
                className="kd-btn kd-btn-primary"
                disabled={busy !== null || lastGroup.trim().length === 0}
              >
                {busy === 'confirm' && <Loader2 size={14} className="animate-spin" />}
                Continue
              </button>
            </div>
          </form>
        </>
      ) : (
        <>
          <div className="mt-3 flex flex-wrap gap-2">
            {!importOnly && (
              <button
                type="button"
                className="kd-btn kd-btn-primary"
                onClick={() => void makeKey()}
                disabled={busy !== null}
              >
                {busy === 'generate' && <Loader2 size={14} className="animate-spin" />}
                Create a key
              </button>
            )}
            <button
              type="button"
              className={importOnly ? 'kd-btn kd-btn-primary' : 'kd-btn kd-btn-outline'}
              onClick={() => {
                setShowImport((v) => !v)
                setError(null)
              }}
              disabled={busy !== null}
              aria-expanded={showImport}
            >
              I already have a key
            </button>
          </div>

          {showImport && (
            <form onSubmit={(e) => void useExistingKey(e)} className="mt-3">
              <label htmlFor="backup-key-import" className="mb-1 block text-xs font-medium text-ink2">
                Your existing recovery key
              </label>
              <div className="flex flex-wrap gap-2">
                <input
                  id="backup-key-import"
                  className="kd-input max-w-72 font-mono"
                  value={importKey}
                  onChange={(e) => setImportKey(e.target.value)}
                  autoComplete="off"
                  spellCheck={false}
                  disabled={busy !== null}
                />
                <button
                  type="submit"
                  className="kd-btn kd-btn-primary"
                  disabled={busy !== null || importKey.trim().length === 0}
                >
                  {busy === 'import' && <Loader2 size={14} className="animate-spin" />}
                  Use this key
                </button>
              </div>
            </form>
          )}
        </>
      )}

      {error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-3 whitespace-normal py-1.5">
          {error}
        </p>
      )}
    </section>
  )
}
