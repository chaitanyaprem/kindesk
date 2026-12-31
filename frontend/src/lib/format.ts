import type { MarkerStatus } from '../types'

/** Warm botanical avatar palette for member monograms. */
export const AVATAR_PALETTE = [
  '#2E7462', // deep sage
  '#B86B58', // terracotta
  '#7A8450', // olive
  '#B08A3E', // warm amber
  '#8A5A83', // plum
  '#4E7A8A', // dusty teal-blue
]

export function avatarColor(seed: string, color?: string | null): string {
  if (color && /^#[0-9a-fA-F]{3,8}$/.test(color)) return color
  let hash = 0
  for (let i = 0; i < seed.length; i++) hash = (hash * 31 + seed.charCodeAt(i)) | 0
  return AVATAR_PALETTE[Math.abs(hash) % AVATAR_PALETTE.length]
}

export function monogram(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 0) return '?'
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase()
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase()
}

export function firstName(name: string): string {
  const trimmed = name.trim()
  return trimmed ? trimmed.split(/\s+/)[0] : 'This member'
}

const MONTHS = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
]

/** ISO date → "3 Apr 2025" (tolerant of null / partial input). */
export function fmtDate(value: string | null | undefined): string {
  if (!value) return '—'
  const d = new Date(value.length <= 10 ? `${value}T00:00:00` : value)
  if (Number.isNaN(d.getTime())) return value
  return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`
}

/** ISO timestamp → "3 Apr 2025, 14:05" in local time (or "Never" for null). */
export function fmtDateTime(value: string | null | undefined): string {
  if (!value) return 'Never'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}, ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

/** Compact lab-value formatting: no trailing .0, keeps significant digits. */
export function fmtNum(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  return String(Number(value.toFixed(4)))
}

export interface StatusMeta {
  label: string
  badgeClass: string
  /** Hex used where an inline style color is required (sparklines, dots). */
  tone: 'ok' | 'warn' | 'bad' | 'neutral'
}

/** Non-alarmist status pill metadata shared by Overview / Reports / Print. */
export function statusMeta(status: MarkerStatus | null | undefined): StatusMeta {
  switch (status) {
    case 'normal':
      return { label: 'Within lab range', badgeClass: 'kd-badge-ok', tone: 'ok' }
    case 'high':
      return { label: 'Above lab range', badgeClass: 'kd-badge-warn', tone: 'warn' }
    case 'low':
      return { label: 'Below lab range', badgeClass: 'kd-badge-bad', tone: 'bad' }
    default:
      return { label: 'Not standardized', badgeClass: 'kd-badge-neutral', tone: 'neutral' }
  }
}

export function cssVar(name: string): string {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim()
}

/** Split comma/newline-separated free text into a clean list. */
export function parseList(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
}

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    try {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      ta.remove()
      return true
    } catch {
      return false
    }
  }
}
