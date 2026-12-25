/* T-0666: langsame Daten laufen nicht im 30-s-Takt mit, werden nach einem
 * Fehler aber sofort wieder versucht. Laeuft die echte Funktion aus
 * `src/sichtbarkeitsPolling.ts`.
 *
 * Lauf (in frontend/):  npm run test:ladezustand
 */
import { execFileSync } from 'node:child_process'
import { existsSync, mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const WURZEL = new URL('..', import.meta.url).pathname
const tmp = mkdtempSync(join(tmpdir(), 't0666-'))
const ziel = join(tmp, 'sichtbarkeitsPolling.js')
try {
  execFileSync(
    join(WURZEL, 'node_modules/typescript/bin/tsc'),
    ['--target', 'es2022', '--module', 'es2022', '--lib', 'es2022,dom', '--outDir', tmp,
      join(WURZEL, 'src/sichtbarkeitsPolling.ts')],
    { stdio: 'pipe', cwd: tmpdir() },
  )
} catch (e) {
  if (!existsSync(ziel)) { console.error(String(e.stdout ?? e)); process.exit(1) }
}
const { gedrosselterAbruf } = await import(ziel)

let fehler = 0
function pruefe(was, ist, soll) {
  const ok = ist === soll
  console.log(`  ${ok ? 'OK  ' : 'FAIL'}  ${was}${ok ? '' : ` (ist ${ist}, soll ${soll})`}`)
  if (!ok) fehler++
}

const TAKT = 30_000, ABSTAND = 5 * 60_000
let jetzt = 0, abrufe = 0, kaputt = false
const lade = gedrosselterAbruf(async () => {
  abrufe++
  if (kaputt) throw new Error('Backend startet')
}, ABSTAND, () => jetzt)

for (jetzt = 0; jetzt < 60 * 60_000; jetzt += TAKT) await lade()
pruefe('eine Stunde im 30-s-Takt ergibt 12 Abrufe', abrufe, 12)

kaputt = true; abrufe = 0
for (let i = 0; i < 3; i++) { await lade(); jetzt += TAKT }
pruefe('nach einem Fehler versucht es jeder Takt', abrufe, 3)
kaputt = false; abrufe = 0
await lade(); jetzt += TAKT; await lade()
pruefe('nach dem Erfolg gilt der Abstand wieder', abrufe, 1)

let offen, laufend = 0
const haengt = gedrosselterAbruf(() => { laufend++; return new Promise(r => { offen = r }) }, ABSTAND, () => jetzt)
const erster = haengt()
await haengt()
pruefe('ein laufender Abruf wird nicht verdoppelt', laufend, 1)
offen(); await erster

if (fehler) { console.log(`\n${fehler} Pruefung(en) fehlgeschlagen`); process.exit(1) }
console.log('\nAlle Pruefungen bestanden')
