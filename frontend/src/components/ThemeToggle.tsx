import { useEffect, useState } from 'react'

type Mode = 'auto' | 'light' | 'dark'
const MODES: { id: Mode; label: string }[] = [
  { id: 'auto', label: 'Auto' },
  { id: 'light', label: 'Light' },
  { id: 'dark', label: 'Dark' },
]

function saved(): Mode {
  try {
    const t = localStorage.getItem('theme')
    return t === 'light' || t === 'dark' ? t : 'auto'
  } catch {
    return 'auto'
  }
}

/** Auto follows the operating system; Light/Dark override it and are remembered in this browser. */
export default function ThemeToggle() {
  const [mode, setMode] = useState<Mode>(saved)

  useEffect(() => {
    const root = document.documentElement
    if (mode === 'auto') root.removeAttribute('data-theme')
    else root.dataset.theme = mode
    try {
      if (mode === 'auto') localStorage.removeItem('theme')
      else localStorage.setItem('theme', mode)
    } catch {
      /* storage unavailable (private mode): the choice just won't persist */
    }
  }, [mode])

  return (
    <div className="theme" role="group" aria-label="Colour theme">
      {MODES.map((m) => (
        <button key={m.id} type="button" aria-pressed={mode === m.id} className={mode === m.id ? 'on' : ''}
          onClick={() => setMode(m.id)}>
          {m.label}
        </button>
      ))}
    </div>
  )
}
