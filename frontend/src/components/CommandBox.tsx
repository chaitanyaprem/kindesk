import { useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { copyText } from '../lib/format'

export function CommandBox({ command }: { command: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2 rounded-xl border border-line bg-raised p-2.5">
      <code className="min-w-0 flex-1 break-all font-mono text-xs">{command}</code>
      <button
        type="button"
        className="kd-btn kd-btn-outline px-3 py-1 text-xs"
        onClick={() => {
          void copyText(command).then(setCopied)
        }}
      >
        {copied ? <Check size={13} /> : <Copy size={13} />}
        {copied ? 'Copied' : 'Copy'}
      </button>
    </div>
  )
}
