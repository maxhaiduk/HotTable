import { useEffect, useRef, useState } from 'react'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import { wsUrl } from '../format'
import { useLang, useT } from '../i18n'

type Target = 'primary' | 'replica'

interface Tab {
  key: string
  target: Target
  label: string
}

// The lab text's "to psql" buttons type into the visible terminal through this event.
export const PASTE_EVENT = 'lab:paste'

let nextKey = 0
const newTab = (target: Target, label: string): Tab => ({ key: `t${nextKey++}`, target, label })

interface Props {
  // Folded, the console is just its tab bar; the sessions keep running.
  open: boolean
  onToggleOpen: () => void
  maximized: boolean
  onToggleMaximize: () => void
}

const Kbd = ({ children }: { children: string }) => (
  <kbd className="ml-1.5 rounded border border-line px-1 font-mono text-[10px] text-slate-600">{children}</kbd>
)

export function Terminals({ open, onToggleOpen, maximized, onToggleMaximize }: Props) {
  const tr = useT()
  const [tabs, setTabs] = useState<Tab[]>(() => [newTab('primary', 'psql 1'), newTab('replica', 'replica')])
  const [active, setActive] = useState(tabs[0].key)

  const addPrimary = () => {
    const n = tabs.filter((t) => t.target === 'primary').length + 1
    const tab = newTab('primary', `psql ${n}`)
    setTabs((list) => [
      ...list.filter((t) => t.target === 'primary'),
      tab,
      ...list.filter((t) => t.target === 'replica'),
    ])
    setActive(tab.key)
  }
  const close = (key: string) => {
    const rest = tabs.filter((t) => t.key !== key)
    setTabs(rest)
    if (active === key) setActive(rest[0].key)
  }
  const restart = () => {
    const tab = tabs.find((t) => t.key === active)
    if (!tab) return
    const fresh = { ...newTab(tab.target, tab.label) }
    setTabs((list) => list.map((t) => (t.key === active ? fresh : t)))
    setActive(fresh.key)
  }
  const primaries = tabs.filter((t) => t.target === 'primary').length

  return (
    <div className="flex h-full flex-col bg-[#070b16]">
      <div className="flex items-center gap-1 border-b border-line px-2">
        {tabs.map((t) => (
          <div
            key={t.key}
            className={`flex items-center border-b-2 ${active === t.key ? 'border-accent' : 'border-transparent'}`}
          >
            <button
              onClick={() => {
                setActive(t.key)
                if (!open) onToggleOpen()
              }}
              className={`py-1.5 pr-1 pl-3 font-mono text-xs ${
                active === t.key ? 'text-slate-100' : 'text-slate-500 hover:text-slate-300'
              }`}
            >
              {t.label}
            </button>
            {t.target === 'primary' && primaries > 1 ? (
              <button
                onClick={() => close(t.key)}
                className="px-1 text-xs text-slate-600 hover:text-stuck"
                title={tr('Закрити сесію', 'Close the session')}
              >
                ×
              </button>
            ) : (
              <span className="w-2" />
            )}
          </div>
        ))}
        <button
          onClick={addPrimary}
          className="px-2 py-1 font-mono text-xs text-accent hover:text-lime-300"
          title={tr('Ще одна сесія psql на primary', 'Another psql session on the primary')}
        >
          + psql
        </button>
        <button
          onClick={restart}
          className="ml-auto px-2 py-1 text-xs text-slate-500 hover:text-slate-200"
          title={tr('Закрити цю сесію psql і відкрити нову', 'Close this psql session and open a new one')}
        >
          {tr('⟳ нова сесія', '⟳ new session')}
        </button>
        <button
          onClick={onToggleMaximize}
          className="px-2 py-1 text-xs text-slate-500 hover:text-slate-200"
          title={
            maximized
              ? tr('Повернути консоль на місце (Ctrl+Shift+X)', 'Put the console back (Ctrl+Shift+X)')
              : tr('Консоль на весь екран (Ctrl+Shift+X)', 'Console full screen (Ctrl+Shift+X)')
          }
        >
          {maximized ? tr('⤡ на місце', '⤡ restore') : tr('⤢ на весь екран', '⤢ full screen')}
          <Kbd>Ctrl+Shift+X</Kbd>
        </button>
        <button
          onClick={onToggleOpen}
          className="px-2 py-1 text-xs text-slate-500 hover:text-slate-200"
          title={
            open
              ? tr('Згорнути консоль у рядок вкладок (Ctrl+`)', 'Fold the console into its tab bar (Ctrl+`)')
              : tr('Розгорнути консоль (Ctrl+`)', 'Unfold the console (Ctrl+`)')
          }
        >
          {open ? tr('▾ згорнути', '▾ fold') : tr('▴ консоль', '▴ console')}
          <Kbd>Ctrl+`</Kbd>
        </button>
      </div>
      {/* Clips xterm's own hidden scrollbar, which keeps the height of a terminal opened while folded. */}
      <div className={`relative min-h-0 flex-1 overflow-hidden ${open ? '' : 'hidden'}`}>
        {tabs.map((t) => (
          <TerminalView key={t.key} target={t.target} visible={active === t.key} open={open} maximized={maximized} />
        ))}
      </div>
    </div>
  )
}

interface ViewProps {
  target: Target
  visible: boolean
  open: boolean
  maximized: boolean
}

function TerminalView({ target, visible, open, maximized }: ViewProps) {
  // A psql session keeps the language it was opened in: switching it would mean a new session.
  const lang = useLang()
  const tr = useT()
  const langRef = useRef(lang)
  const tRef = useRef(tr)
  useEffect(() => {
    langRef.current = lang
    tRef.current = tr
  })
  const box = useRef<HTMLDivElement>(null)
  const fitRef = useRef<() => void>(() => {})
  const typeRef = useRef<(text: string) => void>(() => {})
  const termRef = useRef<Terminal | null>(null)

  useEffect(() => {
    const el = box.current
    if (!el) return
    const term = new Terminal({
      cursorBlink: true,
      fontFamily: 'JetBrains Mono, ui-monospace, Menlo, monospace',
      fontSize: 13,
      theme: { background: '#070b16', foreground: '#cbd5e1', cursor: '#a3e635', selectionBackground: '#334155' },
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(el)
    termRef.current = term

    const ws = new WebSocket(wsUrl(`/ws/term?target=${target}&lang=${langRef.current}`))
    ws.binaryType = 'arraybuffer'
    const encoder = new TextEncoder()
    const resize = () => {
      // A hidden or folded terminal has no size; fitting it would shrink psql's screen to nothing.
      if (el.clientWidth === 0 || el.clientHeight < 20) return
      fit.fit()
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ resize: [term.cols, term.rows] }))
    }
    fitRef.current = resize
    // Typed, not pasted: psql would read a bracketed paste as one line, and a meta-command
    // such as \timing would swallow the SQL after it. The last line waits for Enter.
    typeRef.current = (text) => {
      if (ws.readyState === WebSocket.OPEN) ws.send(encoder.encode(text.split('\n').join('\r')))
    }
    ws.onopen = resize
    ws.onmessage = (e) => term.write(typeof e.data === 'string' ? e.data : new Uint8Array(e.data))
    ws.onclose = () => {
      const note = tRef.current(
        '[сесію закрито: «⟳ нова сесія», щоб відкрити ще одну]',
        '[session closed: «⟳ new session» opens another]',
      )
      term.write(`\r\n\x1b[33m${note}\x1b[0m\r\n`)
    }
    const input = term.onData((data) => {
      if (ws.readyState === WebSocket.OPEN) ws.send(encoder.encode(data))
    })
    const observer = new ResizeObserver(resize)
    observer.observe(el)

    return () => {
      observer.disconnect()
      input.dispose()
      ws.close()
      term.dispose()
      termRef.current = null
    }
  }, [target])

  useEffect(() => {
    if (!visible) return
    if (open) {
      fitRef.current()
      termRef.current?.focus()
    }
    const paste = (e: Event) => {
      typeRef.current((e as CustomEvent<string>).detail)
      termRef.current?.focus()
    }
    window.addEventListener(PASTE_EVENT, paste)
    return () => window.removeEventListener(PASTE_EVENT, paste)
    // Resizing or unfolding the console moves the focus to a button; give it back to the terminal.
  }, [visible, open, maximized])

  // The padding sits on the outer box: FitAddon sizes the terminal to its parent's height and would
  // count a padding on that parent as room for one more row, pushing the last line out of view.
  return (
    <div className={`absolute inset-0 p-2 ${visible ? '' : 'invisible'}`}>
      <div ref={box} className="h-full w-full" />
    </div>
  )
}
