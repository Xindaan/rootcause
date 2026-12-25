/* T-0659: Banner oberhalb der Tabs, solange ein Wartungsfenster offen ist.
 * Ein offenes Fenster setzt Leck-Erkennung und Backfill der Zone aus; ohne
 * Anzeige lief eines vier Wochen unbemerkt (T-0418). Aussehen wie das
 * Sperr-Banner. */
import { useCallback, useEffect, useState } from 'react'
import { beendeWartungsFenster, holeWartungsFenster } from '../api'
import { istAbbruch } from '../hilfsfunktionen'
import { starteSichtbarkeitsIntervall } from '../sichtbarkeitsPolling'
import type { WartungsFenster, Zone } from '../typen'
import { wartungsBannerEintraege } from './wartungs-fenster'
import './KanalSperrBanner.css'

interface Props {
  zonen: ReadonlyArray<Pick<Zone, 'zone_id' | 'name'>>
  /** Uhr aus App.tsx (30-s-Takt). */
  jetzt: number
}

export function WartungsBanner({ zonen, jetzt }: Props) {
  const [fenster, setFenster] = useState<WartungsFenster[]>([])
  const [beendet, setBeendet] = useState<number | null>(null)

  // Bei einem Fehler bleibt der letzte Stand stehen: ein offenes Fenster
  // verschwindet nicht, nur weil ein Abruf scheiterte.
  const laden = useCallback(async (signal?: AbortSignal) => {
    try {
      const r = await holeWartungsFenster(signal)
      if (r.eintraege) setFenster(r.eintraege)
    } catch (e) {
      if (!istAbbruch(e)) console.warn('Wartungsfenster nicht abrufbar', e)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const takt = () => void laden(controller.signal)
    takt()
    const stoppe = starteSichtbarkeitsIntervall(takt, 30_000)
    return () => {
      controller.abort()
      stoppe()
    }
  }, [laden])

  const beenden = async (id: number, rueckfrage: string) => {
    if (!confirm(rueckfrage)) return
    setBeendet(id)
    try {
      await beendeWartungsFenster(id)
    } catch (e) {
      alert(`Beenden fehlgeschlagen: ${e instanceof Error ? e.message : 'unbekannter Fehler'}`)
    } finally {
      setBeendet(null)
    }
    await laden()
  }

  const eintraege = wartungsBannerEintraege(fenster, zonen, jetzt)
  if (eintraege.length === 0) return null
  return (
    <section
      className={`kanal-sperr-banner${eintraege.some(e => e.lange) ? ' ksb-dringend' : ''}`}
      aria-labelledby="wartungs-titel"
    >
      <h2 id="wartungs-titel" className="ksb-titel">
        Wartung aktiv: Leck-Erkennung ausgesetzt
      </h2>
      <ul className="ksb-liste">
        {eintraege.map(e => (
          <li key={e.id} className="ksb-eintrag">
            <span className="ksb-text">
              <strong>{e.zone}</strong> · {e.alter} · {e.grund}
            </span>
            <button
              type="button"
              className="ksb-knopf"
              disabled={beendet === e.id}
              onClick={() => void beenden(e.id, e.rueckfrage)}
            >
              {beendet === e.id ? 'Wird beendet …' : 'Wartung beenden'}
            </button>
          </li>
        ))}
      </ul>
    </section>
  )
}
