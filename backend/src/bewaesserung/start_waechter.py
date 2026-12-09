"""T-0633: Start-Watchdog -- Push, wenn die Entscheidungsschleife nach dem
Start nicht anlaeuft.

**Warum ein eigener Task und nicht ein Trigger im WatchdogJob.** Der
`WatchdogJob` laeuft INNERHALB der Entscheidungsschleife. Haengt der Start
davor, laeuft er nie -- genau der Fall vom 22.10.2026 (16 min Haenger im
Leser-Join, Dashboard antwortete, keine Automatik, kein Push). Dieser
Waechter startet deshalb als erster Schritt in `ausfuehren`, noch vor dem
Aufbau der Dienste, und wartet nur auf ein Signal: den ersten
`entscheidungsloop.heartbeat` (gekoppelt in `main.logge_zyklus_ende`).

Abgedeckt ist ein haengender `await` irgendwo im Start (der Ereignisloop
laeuft, das Dashboard antwortet). Grenzen: (1) ein komplett blockierter
Ereignisloop haelt auch diesen Task an (dann ist auch das Dashboard tot);
(2) eine Absturz-Neustart-Schleife, in der kein Prozess die Frist erreicht,
bleibt stumm (launchd startet nach 30 s neu; 429 und Netzfehler warten seit
T-0617 statt abzustuerzen); (3) ein Haenger in `_lade_konfig_und_speicher`
liegt vor dem Waechter-Start.

Solange kein Heartbeat kommt, prueft der Waechter je Frist erneut: eine
abgelaufene Drossel oder ein gescheiterter Versand fuehrt beim naechsten
Durchgang zum Push (Gate 08.12.: vorher ein Schuss je Prozess).

Frist aus den Logs (Messung 08.12.2026, 266 Starts Mai-Dez.): Start bis
erster Heartbeat Median 75 s, p90 167 s, laengster normaler Start 801 s.
Default 15 min liegt darueber.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import structlog

logger = structlog.get_logger()

TYP_START_HAENGT = "start_haengt"
GLOBAL_ZONE_ID = "_global"   # wie watchdog.GLOBAL_ZONE_ID

# Der aktive Waechter des Prozesses. `melde_heartbeat` ist modulweit, damit
# `logge_zyklus_ende` ihn ohne Durchreichen durch den Loop erreicht.
_aktiv: "StartWaechter | None" = None


def melde_heartbeat() -> None:
    """Vom Heartbeat des Entscheidungsloops aufgerufen. Ohne Waechter no-op."""
    if _aktiv is not None:
        _aktiv.heartbeat()


class StartWaechter:
    def __init__(
        self, *, speicher, benachrichtiger, empfaenger: str,
        frist_s: float, throttle_s: float,
    ):
        self._speicher = speicher
        self._benachrichtiger = benachrichtiger
        self._empfaenger = empfaenger
        self._frist_s = frist_s
        self._throttle_s = throttle_s
        self._heartbeat = asyncio.Event()
        self.phase = "start"
        self.alarm_gesendet = False

    def heartbeat(self) -> None:
        self._heartbeat.set()

    def setze_phase(self, phase: str) -> None:
        """Letzter erreichter Startschritt, damit der Push sagt, WO es haengt."""
        self.phase = phase

    async def laufe(self) -> None:
        """Bis zum ersten Heartbeat warten; ab Fristablauf je Frist pushen, bis ein Push durchgeht.

        Nach einem Alarm weiter warten: kommt der Heartbeat doch noch, folgt
        eine Entwarnung, damit niemand auf einen alten Alarm hin eingreift.
        """
        try:
            await self._laufe()
        except Exception:
            # Ein toter Waechter darf nicht still verschwinden.
            logger.exception("start_waechter.fehler")

    async def _laufe(self) -> None:
        if await self._warte_heartbeat():
            return
        frist_min = round(self._frist_s / 60)
        while True:
            logger.error("start_waechter.kein_heartbeat", frist_min=frist_min, phase=self.phase)
            if not self.alarm_gesendet:
                self.alarm_gesendet = await self._sende_gedrosselt(
                    f"Gardena-Dienst: Entscheidungsschleife seit {frist_min}+ min "
                    f"nach dem Start nicht angelaufen (letzter Startschritt: "
                    f"{self.phase}). Keine Automatik, keine Sensor-Pruefung. "
                    f"Service-Logs pruefen."
                )
            if await self._warte_heartbeat():
                break
        logger.warning("start_waechter.heartbeat_nachgeholt", phase=self.phase)
        if self.alarm_gesendet:
            await self._sende(
                "Gardena-Dienst: Entscheidungsschleife laeuft jetzt doch "
                "(Entwarnung zum Start-Alarm)."
            )

    async def _warte_heartbeat(self) -> bool:
        try:
            await asyncio.wait_for(self._heartbeat.wait(), timeout=self._frist_s)
            return True
        except asyncio.TimeoutError:
            return False

    async def _sende_gedrosselt(self, text: str) -> bool:
        jetzt = datetime.now()
        try:
            zuletzt = await self._speicher.hole_letzten_watchdog_push(
                TYP_START_HAENGT, GLOBAL_ZONE_ID,
            )
        except Exception:
            # Drossel nicht lesbar: lieber ein Push zu viel als ein stiller Haenger.
            logger.exception("start_waechter.drossel_lesefehler")
            zuletzt = None
        if zuletzt is not None and (jetzt - zuletzt).total_seconds() < self._throttle_s:
            logger.info("start_waechter.gedrosselt", zuletzt=str(zuletzt))
            return False
        if not await self._sende(text):
            return False
        try:
            await self._speicher.setze_watchdog_push(TYP_START_HAENGT, GLOBAL_ZONE_ID, jetzt)
        except Exception:
            logger.exception("start_waechter.drossel_schreibfehler")
        return True

    async def _sende(self, text: str) -> bool:
        if not self._empfaenger:
            logger.warning("start_waechter.kein_empfaenger")
            return False
        try:
            erfolg = bool(await self._benachrichtiger.sende_text(self._empfaenger, text))
        except Exception:
            logger.exception("start_waechter.sendefehler")
            return False
        if erfolg:
            logger.warning("start_waechter.push", text=text[:80])
        return erfolg


def starte(waechter: StartWaechter) -> asyncio.Task:
    """Waechter registrieren (fuer `melde_heartbeat`) und als Task starten."""
    global _aktiv
    _aktiv = waechter
    return asyncio.create_task(waechter.laufe(), name="start_waechter")


async def beende(task: asyncio.Task | None) -> None:
    """Task abbrechen und Registrierung loesen (Aufraeumpfad von `ausfuehren`)."""
    global _aktiv
    _aktiv = None
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
