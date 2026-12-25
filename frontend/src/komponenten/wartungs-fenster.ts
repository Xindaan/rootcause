import type { WartungsFenster, Zone } from '../typen'

/** T-0659: Texte fuer das Banner "Wartung aktiv". Reine Funktion, damit der
 *  Node-Test (`npm run test:wartung`) sie ohne React pruefen kann. */

export interface WartungsBannerEintrag {
  id: number
  zone: string
  /** "seit 3 Tagen" */
  alter: string
  grund: string
  /** Offen seit mehr als 7 Tagen, dieselbe Grenze wie die Ops-Warnung im
   *  Backend (`wartungs_fenster.lange_offen`). */
  lange: boolean
  rueckfrage: string
}

const TAG_MS = 86_400_000

function alterText(ms: number): string {
  const tage = Math.floor(ms / TAG_MS)
  if (tage >= 1) return `seit ${tage} ${tage === 1 ? 'Tag' : 'Tagen'}`
  const stunden = Math.floor(ms / 3_600_000)
  if (stunden >= 1) return `seit ${stunden} ${stunden === 1 ? 'Stunde' : 'Stunden'}`
  return 'seit weniger als einer Stunde'
}

/** Ein Eintrag je offenem Fenster, das aelteste zuerst. `von_am` ist naive
 *  Lokalzeit, JavaScript liest sie ohne Zonenangabe genauso. */
export function wartungsBannerEintraege(
  fenster: ReadonlyArray<WartungsFenster>,
  zonen: ReadonlyArray<Pick<Zone, 'zone_id' | 'name'>>,
  jetzt: number,
): WartungsBannerEintrag[] {
  const namen = new Map(zonen.map(z => [z.zone_id, z.name]))
  return fenster
    .filter(f => f.bis_am === null)
    .sort((a, b) => a.von_am.localeCompare(b.von_am))
    .map(f => {
      const zone = namen.get(f.zone_id) || f.zone_id
      const ms = jetzt - new Date(f.von_am).getTime()
      return {
        id: f.id,
        zone,
        alter: Number.isNaN(ms) ? 'Beginn unbekannt' : alterText(ms),
        grund: f.grund.trim() || 'ohne Begründung',
        lange: ms > 7 * TAG_MS,
        rueckfrage:
          `Wartung für ${zone} beenden?\n\n` +
          'Danach laufen Leck-Erkennung und Ereignis-Nachtrag dort wieder. ' +
          'Die Messwerte aus der Wartung bleiben aus dem Training heraus.',
      }
    })
}
