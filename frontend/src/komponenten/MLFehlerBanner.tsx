/* MLFehlerBanner — T-0108.
 *
 * Globales Banner ueber allen Dashboard-Tabs. Warnt, sobald einer der
 * ML-Hintergrund-Jobs zuletzt mit einem Crash geendet hat. T-0664: der Stand
 * kommt aus dem gemeinsamen Abruf in App.tsx, kein eigener Poll.
 *
 * Hintergrund: Vor T-0108 wurden Job-Crashes nur via `logger.exception`
 * geloggt — ein stiller Ausfall blieb bis zur naechsten manuellen
 * Log-Sichtung unentdeckt. Das Backend fuehrt jetzt pro Job ein
 * `letzter_fehler`-Feld, das beim naechsten erfolgreichen Lauf wieder
 * geleert wird; entsprechend verschwindet dieses Banner von selbst.
 */
import { datumZeitFormat } from '../hilfsfunktionen'
import type { MLStatus } from '../typen'
import { mlJobFehler } from './ladezustand'
import './MLFehlerBanner.css'

export function MLFehlerBanner({ status }: { status: MLStatus | null }) {
  const fehlerListe = mlJobFehler(status)

  if (fehlerListe.length === 0) return null

  return (
    <div className="mfb-banner" role="alert">
      <span className="mfb-icon" aria-hidden="true">⚠️</span>
      <div className="mfb-inhalt">
        <strong>
          {fehlerListe.length === 1
            ? 'Ein ML-Hintergrund-Job ist fehlgeschlagen'
            : `${fehlerListe.length} ML-Hintergrund-Jobs sind fehlgeschlagen`}
        </strong>
        <ul className="mfb-liste">
          {fehlerListe.map(({ job, fehler }) => (
            <li key={job}>
              <span className="mfb-job">{job}</span>: {fehler.typ} — {fehler.nachricht}
              <span className="mfb-zeit"> ({datumZeitFormat(fehler.zeit)})</span>
            </li>
          ))}
        </ul>
        <span className="mfb-hinweis">
          Verschwindet automatisch, sobald der Job wieder erfolgreich läuft.
        </span>
      </div>
    </div>
  )
}

export default MLFehlerBanner
