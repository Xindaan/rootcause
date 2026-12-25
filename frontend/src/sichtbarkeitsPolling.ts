/* T-0460: Ersatz fuer nacktes setInterval bei Polling-Effekten. Pausiert,
 * solange der Tab im Hintergrund liegt (document.hidden), und holt beim
 * Zurueckkehren einmal sofort nach statt bis zum naechsten regulaeren Tick
 * zu warten. Bewusst eine normale Funktion, kein React-Hook (`use*`-Praefix
 * vermieden) -- sie wird aus bestehenden useEffect-Bodies heraus aufgerufen,
 * die schon eigene Deps/AbortController haben; ein echter Hook duerfte dort
 * nicht verschachtelt aufgerufen werden (Rules of Hooks). */
export function starteSichtbarkeitsIntervall(callback: () => void, delayMs: number): () => void {
  let id: number | undefined

  const stop = () => {
    if (id !== undefined) {
      window.clearInterval(id)
      id = undefined
    }
  }
  const start = () => {
    if (id !== undefined) return
    id = window.setInterval(callback, delayMs)
  }
  const handleVisibility = () => {
    if (document.hidden) {
      stop()
    } else {
      callback()
      start()
    }
  }

  if (!document.hidden) start()
  document.addEventListener('visibilitychange', handleVisibility)

  return () => {
    document.removeEventListener('visibilitychange', handleVisibility)
    stop()
  }
}

/* T-0666: Abruf, der im schnellen Takt aufgerufen werden darf, aber nur alle
 * `abstandMs` wirklich laeuft. Gezaehlt wird ab dem letzten ERFOLG: scheitert
 * ein Abruf (Backend startet gerade), versucht es der naechste Takt sofort
 * wieder, statt die Anzeige fuer den ganzen Abstand leer zu lassen. Ein noch
 * laufender Abruf wird nicht verdoppelt. */
export function gedrosselterAbruf(
  abruf: () => Promise<void>, abstandMs: number, uhr: () => number = Date.now,
): () => Promise<void> {
  let letzterErfolg: number | null = null
  let laeuft = false
  return async () => {
    if (laeuft) return
    if (letzterErfolg != null && uhr() - letzterErfolg < abstandMs) return
    laeuft = true
    try {
      await abruf()
      letzterErfolg = uhr()
    } catch {
      /* naechster Takt versucht es erneut */
    } finally {
      laeuft = false
    }
  }
}
