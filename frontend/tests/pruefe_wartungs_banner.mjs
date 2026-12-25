/* T-0659: Banner "Wartung aktiv". Laeuft die echte Funktion aus
 * `src/komponenten/wartungs-fenster.ts` und prueft ihr Ergebnis.
 *
 * Lauf (in frontend/):  npm run test:wartung
 */
import { execFileSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const WURZEL = new URL('..', import.meta.url).pathname
const tmp = mkdtempSync(join(tmpdir(), 't0659-'))
const kopie = join(tmp, 'wartungs-fenster.ts')
writeFileSync(kopie, readFileSync(
  join(WURZEL, 'src/komponenten/wartungs-fenster.ts'), 'utf8',
).replace(/^import type .*$/gm, ''))
const ziel = join(tmp, 'wartungs-fenster.js')
try {
  execFileSync(
    join(WURZEL, 'node_modules/typescript/bin/tsc'),
    ['--target', 'es2022', '--module', 'es2022', '--outDir', tmp, kopie],
    { stdio: 'pipe', cwd: tmpdir() },
  )
} catch (e) {
  if (!existsSync(ziel)) { console.error(String(e.stdout ?? e)); process.exit(1) }
}
const { wartungsBannerEintraege } = await import(ziel)

let fehler = 0
function pruefe(was, ist, soll) {
  const ok = ist === soll
  console.log(`  ${ok ? 'OK  ' : 'FAIL'}  ${was}${ok ? '' : `\n        ist:  ${ist}\n        soll: ${soll}`}`)
  if (!ok) fehler++
}

const zonen = [{ zone_id: 'hecke', name: 'Hecke' }]
const f = (id, von_am, extra = {}) => ({
  id, zone_id: 'hecke', von_am, bis_am: null, grund: 'Sensor umgesetzt', angelegt_am: von_am, ...extra,
})
const jetzt = new Date('2026-12-22T12:00:00').getTime()

const e = wartungsBannerEintraege([
  f(1, '2026-12-22T09:30:00'),
  f(2, '2026-11-24T12:00:00', { grund: ' ' }),
  f(3, '2026-12-01T12:00:00', { bis_am: '2026-12-02T12:00:00' }),
], zonen, jetzt)
pruefe('nur offene Fenster, aeltestes zuerst', e.map(x => x.id).join(), '2,1')
pruefe('Alter in Tagen', e[0].alter, 'seit 28 Tagen')
pruefe('vier Wochen offen -> lange', e[0].lange, true)
pruefe('fehlender Grund wird benannt', e[0].grund, 'ohne Begründung')
pruefe('Alter in Stunden', e[1].alter, 'seit 2 Stunden')
pruefe('frisch -> nicht lange', e[1].lange, false)
pruefe('Anzeigename statt Kennung', e[1].zone, 'Hecke')
pruefe('Einzahl', wartungsBannerEintraege([f(4, '2026-12-21T11:00:00')], zonen, jetzt)[0].alter, 'seit 1 Tag')
pruefe('unlesbarer Beginn', wartungsBannerEintraege([f(5, 'kaputt')], [], jetzt)[0].alter, 'Beginn unbekannt')
pruefe('nichts offen -> kein Eintrag', wartungsBannerEintraege([], zonen, jetzt).length, 0)

process.exit(fehler === 0 ? 0 : 1)
