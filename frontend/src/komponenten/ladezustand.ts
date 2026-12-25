/* T-0664: was eine Kachel nach einem Fehlabruf zeigt. Regeln ohne React,
 * damit `npm run test:ladezustand` sie direkt ausfuehren kann. */

import type { MLJobFehler, MLStatus, Messwert, SnapshotFenster } from '../typen'

/** Ladefehler und Aktionsfehler getrennt: der naechste gelungene Abruf raeumt
 *  nur den Ladefehler weg, die Meldung zum eigenen Klick bleibt stehen. */
export interface Fehlerstand { laden: string | null; aktion: string | null }
export const OHNE_FEHLER: Fehlerstand = { laden: null, aktion: null }

export function fehlerNach(
  vorher: Fehlerstand, art: keyof Fehlerstand, fehler: string | null,
): Fehlerstand {
  return vorher[art] === fehler ? vorher : { ...vorher, [art]: fehler }
}

const ML_JOBS = [
  ['retrain', 'Auto-Retrain'],
  ['response_retrain', 'Response-Retrain'],
  ['kalibrierung', 'Kalibrierung'],
  ['skalen_mapping', 'Skalen-Abgleich'],
  ['physik_diagnose', 'Trocknungsrate (Physik)'],
  ['wirkung_fit', 'Gießwirkung'],
] as const

/** Alle ML-Hintergrund-Jobs, deren letzter Lauf gescheitert ist. */
export function mlJobFehler(
  status: MLStatus | null,
): { job: string; fehler: MLJobFehler }[] {
  return ML_JOBS.flatMap(([schluessel, job]) => {
    const fehler = status?.[schluessel]?.letzter_fehler
    return fehler ? [{ job, fehler }] : []
  })
}

/** Verlauf fuer den Drawer: fehlt der gewaehlte Zeitraum, der laengste
 *  vorhandene kuerzere, mit Hinweis statt leerer Flaeche. */
export function drawerVerlauf(
  messwerte: Partial<Record<SnapshotFenster, Messwert[]>>,
  gewaehlt: SnapshotFenster,
  ladefehler: string | null,
): { zeitraum: SnapshotFenster; punkte: Messwert[]; hinweis: string | null } {
  const punkte = messwerte[gewaehlt] ?? []
  if (punkte.length > 1) return { zeitraum: gewaehlt, punkte, hinweis: null }
  const grund = ladefehler
    ? `Verlauf über ${gewaehlt} konnte nicht geladen werden (${ladefehler}).`
    : `Für ${gewaehlt} liegt noch kein Verlauf vor.`
  const reihe: SnapshotFenster[] = ['30d', '7d', '48h', '24h']
  for (const z of reihe.slice(reihe.indexOf(gewaehlt) + 1)) {
    const ersatz = messwerte[z] ?? []
    if (ersatz.length > 1) {
      return { zeitraum: z, punkte: ersatz, hinweis: `${grund} Gezeigt werden ${z}.` }
    }
  }
  return { zeitraum: gewaehlt, punkte, hinweis: grund }
}

/** Letzter Stand einer Kachel samt der Abfrage, zu der er gehoert. */
export interface Kachelstand<T> {
  schluessel: string
  daten: T | null
  fehler: string | null
}

/** Nach einem Fehlabruf bleiben die Zahlen stehen und werden gekennzeichnet,
 *  aber nur, wenn sie zur selben Abfrage gehoeren (Zone + Zeitfenster). */
export function kachelNachFehler<T>(
  vorher: Kachelstand<T> | null, schluessel: string, fehler: string,
): Kachelstand<T> {
  return {
    schluessel,
    daten: vorher?.schluessel === schluessel ? vorher.daten : null,
    fehler,
  }
}
