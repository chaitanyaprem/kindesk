import { useState, type FormEvent } from 'react'
import { Eye, EyeOff, Lock, ShieldCheck } from 'lucide-react'
import { ApiError, login } from '../lib/api'
import { Crest } from './Crest'

interface Props {
  /** Called once the passphrase is accepted; may be async — awaited inside the
   * submit try/finally so the form stays busy while the app session boots. */
  onSuccess: () => void | Promise<void>
  /** Why the app closed, when it was not the user signing out here. */
  notice?: string | null
}

export function LoginGate({ onSuccess, notice }: Props) {
  const [passphrase, setPassphrase] = useState('')
  const [show, setShow] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (!passphrase || busy) return
    setBusy(true)
    setError(null)
    try {
      await login(passphrase)
      setPassphrase('')
      await onSuccess()
    } catch (err) {
      setError(
        err instanceof ApiError && err.status === 401
          ? 'That household passphrase did not match. Please try again.'
          : err instanceof Error
            ? err.message
            : 'Sign-in failed. Please try again.',
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-backdrop px-4">
      <div className="kd-card w-full max-w-md p-8 shadow-xl">
        <div className="flex flex-col items-center text-center">
          <Crest size={52} />
          <h1 className="mt-4 font-serif text-3xl tracking-tight">KinDesk</h1>
          <p className="mt-1 text-sm text-ink2">
            Your family's private medical companion — running entirely on your
            own hardware.
          </p>
        </div>

        {notice && (
          <p role="status" className="mt-6 text-center text-sm text-ink2">
            {notice}
          </p>
        )}

        <form onSubmit={submit} className="mt-8 space-y-4">
          <label htmlFor="passphrase" className="block text-sm font-medium text-ink2">
            Household passphrase
          </label>
          <div className="relative">
            <Lock
              size={16}
              className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink3"
            />
            <input
              id="passphrase"
              type={show ? 'text' : 'password'}
              className="kd-input pl-9 pr-10"
              autoComplete="current-password"
              placeholder="Enter your household passphrase"
              value={passphrase}
              onChange={(e) => setPassphrase(e.target.value)}
              autoFocus
            />
            <button
              type="button"
              onClick={() => setShow((s) => !s)}
              className="absolute right-2 top-1/2 -translate-y-1/2 rounded-full p-1.5 text-ink3 hover:text-ink"
              aria-label={show ? 'Hide passphrase' : 'Show passphrase'}
            >
              {show ? <EyeOff size={16} /> : <Eye size={16} />}
            </button>
          </div>

          {error && (
            <p role="alert" className="kd-badge kd-badge-bad w-full justify-center py-2">
              {error}
            </p>
          )}

          <button type="submit" className="kd-btn kd-btn-primary w-full py-2.5" disabled={busy}>
            {busy ? 'Signing in…' : 'Sign in'}
          </button>
        </form>

        <div className="mt-6 flex items-center justify-center gap-2 border-t border-line pt-5 text-xs text-ink3">
          <ShieldCheck size={14} className="text-sage" />
          <span>Saved locally in your vault · Zero cloud uploads</span>
        </div>
      </div>
    </div>
  )
}
