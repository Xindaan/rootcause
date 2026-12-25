/* T-0664: Anzeige nach Fehlabrufen. Laeuft die echten Funktionen aus
 * `src/komponenten/ladezustand.ts`.
 *
 * Lauf (in frontend/):  npm run test:ladezustand
 */
import { execFileSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const WURZEL = new URL('..', import.meta.url).pathname
const tmp = mkdtempSync(join(tmpdir(), 't0664-'))
const kopie = join(tmp, 'ladezustand.ts')
writeFileSync(kopie, readFileSync(
  join(WURZEL, 'src/komponenten/ladezustand.ts'), 'utf8',
).replace(/^import type .*$/gm, ''))
const ziel = join(tmp, 'ladezustand.js')
try {
  execFileSync(
    join(WURZEL, 'node_modules/typescript/bin/tsc'),
    ['--target', 'es2022', '--module', 'es2022', '--outDir', tmp, kopie],
    { stdio: 'pipe', cwd: tmpdir() },
  )
} catch (e) {
  if (!existsSync(ziel)) { console.error(String(e.stdout ?? e)); process.exit(1) }
}
const { OHNE_FEHLER, fehlerNach, mlJobFehler, drawerVerlauf, kachelNachFehler } = await import(ziel)

let fehler = 0
function pruefe(was, ist, soll) {
  const a = JSON.stringify(ist), b = JSON.stringify(soll)
  console.log(`  ${a === b ? 'OK  ' : 'FAIL'}  ${was}${a === b ? '' : `\n        ist:  ${a}\n        soll: ${b}`}`)
  if (a !== b) fehler++
}

// Sensor-Sprung-Banner
let s = fehlerNach(OHNE_FEHLER, 'laden', 'HTTP 500')
s = fehlerNach(s, 'laden', null)
pruefe('gelungener Abruf raeumt den Ladefehler', s, { laden: null, aktion: null })
s = fehlerNach({ laden: 'HTTP 500', aktion: 'HTTP 429' }, 'laden', null)
pruefe('Fehler zum eigenen Klick bleibt', s, { laden: null, aktion: 'HTTP 429' })
pruefe('ohne Aenderung dieselbe Referenz', fehlerNach(OHNE_FEHLER, 'laden', null) === OHNE_FEHLER, true)

// ML-Banner: alle sechs Jobs aus /api/ml/status
const f = { zeit: '2026-12-22T10:00:00', typ: 'ValueError', nachricht: 'x' }
const block = { aktiv: true, letzter_erfolg: null, letzter_fehler: f }
const alle = ['retrain', 'response_retrain', 'kalibrierung', 'skalen_mapping', 'physik_diagnose', 'wirkung_fit']
const api = readFileSync(join(WURZEL, '../backend/src/bewaesserung/api_server.py'), 'utf8')
const status = api.slice(api.indexOf('async def ml_status('), api.indexOf('return basis', api.indexOf('async def ml_status(')))
pruefe('Backend meldet genau diese Jobs', [...status.matchAll(/basis\["(\w+)"\] = \{/g)].map(m => m[1]).sort(), [...alle].sort())
for (const job of alle) pruefe(`${job} wird gemeldet`, mlJobFehler({ [job]: block }).length, 1)
pruefe('ohne Fehler leer', mlJobFehler({ retrain: { ...block, letzter_fehler: null } }), [])
pruefe('ohne Status leer', mlJobFehler(null), [])

// Drawer
const p = n => Array.from({ length: n }, (_, i) => ({ i }))
let v = drawerVerlauf({ '24h': p(2), '48h': p(3) }, '30d', 'HTTP 503')
pruefe('Rueckfall auf 48h', [v.zeitraum, v.punkte.length], ['48h', 3])
pruefe('mit Ladefehler', v.hinweis, 'Verlauf über 30d konnte nicht geladen werden (HTTP 503). Gezeigt werden 48h.')
v = drawerVerlauf({ '30d': p(9), '48h': p(3) }, '30d', 'HTTP 503')
pruefe('vorhandene Daten ohne Hinweis', [v.zeitraum, v.hinweis], ['30d', null])
v = drawerVerlauf({ '30d': p(9), '24h': p(1) }, '24h', null)
pruefe('kein laengerer Zeitraum als Ersatz', [v.zeitraum, v.hinweis], ['24h', 'Für 24h liegt noch kein Verlauf vor.'])

// Wasser-Bilanz
const alt = { schluessel: 'hecke|24h', daten: { liter: 3 }, fehler: null }
pruefe('Zahlen bleiben gekennzeichnet stehen', kachelNachFehler(alt, 'hecke|24h', 'HTTP 500'), { ...alt, fehler: 'HTTP 500' })
pruefe('nie unter fremdem Zeitfenster', kachelNachFehler(alt, 'hecke|7d', 'HTTP 500').daten, null)
pruefe('erster Abruf scheitert', kachelNachFehler(null, 'hecke|24h', 'HTTP 500').fehler, 'HTTP 500')

process.exit(fehler === 0 ? 0 : 1)
