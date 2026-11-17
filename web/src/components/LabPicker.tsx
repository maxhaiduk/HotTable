import { useEffect, useRef, useState } from 'react'
import type { LabCatalog, LabEntry, LabInfo } from '../types'
import { labNumber, labTitle } from '../format'
import { useLang, useT } from '../i18n'

interface Props {
  current: LabInfo['lab'] | undefined
  running: boolean
  onSwitched: (info: LabInfo) => void
}

// The lab's title in the header, and a menu of the catalogue to switch to another lab.
export function LabPicker({ current, running, onSwitched }: Props) {
  const t = useT()
  const lang = useLang()
  const [open, setOpen] = useState(false)
  const [labs, setLabs] = useState<LabEntry[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const root = useRef<HTMLDivElement>(null)

  // The catalogue is read afresh on every opening: labd picks up new labs and seeded tables.
  useEffect(() => {
    if (!open) return
    setError('')
    fetch(`/api/labs?lang=${lang}`)
      .then((r) => (r.ok ? r.json() : r.text().then((t) => Promise.reject(new Error(t)))))
      .then((catalog: LabCatalog) => setLabs(catalog.labs))
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [open, lang])

  useEffect(() => {
    if (!open) return
    const onClick = (e: MouseEvent) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    window.addEventListener('mousedown', onClick)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onClick)
      window.removeEventListener('keydown', onKey)
    }
  }, [open])

  const pick = async (lab: LabEntry) => {
    if (lab.id === current?.id) {
      setOpen(false)
      return
    }
    if (
      running &&
      !window.confirm(
        t(
          'Навантаження працює. Зупинити його й перейти до іншої лаби?',
          'The load is running. Stop it and go to another lab?',
        ),
      )
    )
      return
    setBusy(true)
    setError('')
    try {
      const response = await fetch(`/api/lab?lang=${lang}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: lab.id }),
      })
      if (!response.ok) throw new Error(await response.text())
      onSwitched(await response.json())
      setOpen(false)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div ref={root} className="relative min-w-0">
      <button
        onClick={() => setOpen((o) => !o)}
        className="flex min-w-0 max-w-full items-center gap-2 rounded px-1.5 py-0.5 hover:bg-line"
        title={t('Перейти до іншої лаби', 'Go to another lab')}
      >
        {current && (
          <span className="shrink-0 font-mono text-xs text-accent">
            {t('Лаба', 'Lab')} {labNumber(current.id)}
          </span>
        )}
        <span className="truncate text-sm font-semibold text-slate-100">{current ? labTitle(current, lang) : '…'}</span>
        <span className="shrink-0 text-xs text-slate-500">▾</span>
      </button>
      {open && (
        <div className="absolute left-0 top-full z-30 mt-1 w-[26rem] max-w-[90vw] rounded-md border border-line bg-panel p-1 shadow-xl">
          {labs === null && !error && (
            <div className="px-3 py-2 text-xs text-slate-500">{t('Завантаження…', 'Loading…')}</div>
          )}
          {labs?.map((lab) => {
            const isCurrent = lab.id === current?.id
            return (
              <button
                key={lab.id}
                onClick={() => pick(lab)}
                disabled={busy}
                className={`flex w-full items-baseline gap-3 rounded px-3 py-2 text-left hover:bg-line disabled:opacity-50 ${
                  isCurrent ? 'bg-line/60' : ''
                }`}
              >
                <span className="w-5 shrink-0 font-mono text-xs text-accent">{labNumber(lab.id)}</span>
                <span className="min-w-0 flex-1">
                  <span className="block text-sm text-slate-100">{labTitle(lab, lang)}</span>
                  {lab.seeded === false && (
                    <span className="block font-mono text-[11px] text-amber-400">
                      {t('немає', 'no')} {lab.table}: make seed LAB=labs/{lab.id}
                    </span>
                  )}
                </span>
                {isCurrent && <span className="shrink-0 text-xs text-accent">✓</span>}
              </button>
            )
          })}
          {error && <div className="px-3 py-2 text-xs text-stuck">{error}</div>}
        </div>
      )}
    </div>
  )
}
