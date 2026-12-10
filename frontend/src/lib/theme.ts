/**
 * Theme mode persistence: "system" | "light" | "dark" stored in localStorage.
 * The effective appearance is written to `document.documentElement[data-theme]`
 * so index.css token overrides apply. Defaults to Botanical-Espresso Dark when
 * the system prefers dark; smooth switching between all three modes.
 */

export type ThemeMode = 'system' | 'light' | 'dark'
export type EffectiveTheme = 'light' | 'dark'

const STORAGE_KEY = 'kindesk.theme'

function mediaQuery(): MediaQueryList {
  return window.matchMedia('(prefers-color-scheme: dark)')
}

export function getThemeMode(): ThemeMode {
  try {
    const v = localStorage.getItem(STORAGE_KEY)
    if (v === 'light' || v === 'dark' || v === 'system') return v
  } catch {
    /* storage unavailable (private mode etc.) — fall through */
  }
  return 'system'
}

export function systemPrefersDark(): boolean {
  return mediaQuery().matches
}

export function effectiveTheme(mode: ThemeMode = getThemeMode()): EffectiveTheme {
  if (mode === 'system') return systemPrefersDark() ? 'dark' : 'light'
  return mode
}

export const THEME_CHANGE_EVENT = 'kindesk-theme-change'

export function applyTheme(): void {
  const theme = effectiveTheme()
  document.documentElement.setAttribute('data-theme', theme)
  window.dispatchEvent(new CustomEvent<EffectiveTheme>(THEME_CHANGE_EVENT, { detail: theme }))
}

export function setThemeMode(mode: ThemeMode): void {
  try {
    localStorage.setItem(STORAGE_KEY, mode)
  } catch {
    /* non-fatal */
  }
  applyTheme()
}

/**
 * 2-state header comfort toggle: flips the current appearance. When the flipped
 * appearance matches what the system would pick anyway, the explicit override
 * is cleared (back to "system").
 */
export function toggleAppearance(): void {
  const current = effectiveTheme()
  const target: EffectiveTheme = current === 'dark' ? 'light' : 'dark'
  const systemTarget = systemPrefersDark() ? 'dark' : 'light'
  setThemeMode(target === systemTarget ? 'system' : target)
}

/** Load persisted mode, apply it, and follow system changes while in system mode. */
export function initTheme(): void {
  applyTheme()
  mediaQuery().addEventListener('change', () => {
    if (getThemeMode() === 'system') applyTheme()
  })
}
