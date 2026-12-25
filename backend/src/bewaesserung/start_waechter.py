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

**T-0681: laufende Ueberwachung.** Mit `loop_frist_s` endet der Waechter
nicht beim ersten Heartbeat, sondern wacht weiter: bleibt der Heartbeat
`loop_frist_s` lang aus, kommt ein Push "Entscheidungsschleife steht"
(eigene Drossel `TYP_LOOP_STEHT`, `LOOP_DROSSEL_S`), beim naechsten
Heartbeat die Entwarnung. Abgedeckt: der Entscheidungs-Task stirbt oder haengt
bei laufendem Prozess (er hat keinen Done-Callback, und alle WatchdogJob-
Trigger laufen in ihm). NICHT abgedeckt: der Prozess ist weg (Fall 28.09.:
SIGTERM, launchd startet einen sauberen Exit nicht neu, 18,5 h ohne Dienst) --
das sieht nur ein Pruefer ausserhalb des Prozesses. Ausloeser 01.09.-14.12.:
keiner (Gate T-0681, Logauswertung). Frist 30 min:
Heartbeat-Abstand Median 5,0 min, p99 6,0 min (3699 Abstaende ab 30.11.).
Laptop-Schlaf ist kein Ausfall: die Wartezeit laeuft auf der monotonen Uhr
des Ereignisloops, die auf macOS im Schlaf steht; nach dem Aufwachen zaehlt
die Frist weiter, waehrend der Loop seinen naechsten Zyklus faehrt.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import structlog

logger = structlog.get_logger()

TYP_START_HAENGT = "start_haengt"
TYP_LOOP_STEHT = "loop_steht"          # T-0681
LOOP_FRIST_S = 30 * 60                 # T-0681, Begruendung im Modulkopf
#: T-0681 Gate B2: kuerzer als die 24-h-Drossel des Start-Alarms, damit ein
#: zweiter Stillstand nach Entwarnung oder Neustart nicht einen Tag stumm bleibt.
LOOP_DROSSEL_S = 3 * 3600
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
        loop_frist_s: float | None = None,
    ):
        self._speicher = speicher
        self._benachrichtiger = benachrichtiger
        self._empfaenger = empfaenger
        self._frist_s = frist_s
        self._throttle_s = throttle_s
        # T-0681: None = alter Ablauf (Waechter endet beim ersten Heartbeat).
        self._loop_frist_s = loop_frist_s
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
        await self._start_phase()
        if self._loop_frist_s is None:
            return
        while True:
            await self._loop_phase(self._loop_frist_s)

    async def _start_phase(self) -> None:
        if await self._warte_heartbeat(self._frist_s):
            return
        frist_min = round(self._frist_s / 60)
        while True:
            logger.error("start_waechter.kein_heartbeat", frist_min=frist_min, phase=self.phase)
            if not self.alarm_gesendet:
                self.alarm_gesendet = await self._sende_gedrosselt(
                    TYP_START_HAENGT,
                    f"Gardena-Dienst: Entscheidungsschleife seit {frist_min}+ min "
                    f"nach dem Start nicht angelaufen (letzter Startschritt: "
                    f"{self.phase}). Keine Automatik, keine Sensor-Pruefung. "
                    f"Service-Logs pruefen."
                )
            if await self._warte_heartbeat(self._frist_s):
                break
        logger.warning("start_waechter.heartbeat_nachgeholt", phase=self.phase)
        if self.alarm_gesendet:
            await self._sende(
                "Gardena-Dienst: Entscheidungsschleife laeuft jetzt doch "
                "(Entwarnung zum Start-Alarm)."
            )

    async def _loop_phase(self, frist_s: float) -> None:
        """T-0681: eine Wachperiode im laufenden Betrieb. Kehrt zurueck,
        sobald ein Heartbeat kam (nach einem Alarm mit Entwarnung)."""
        if await self._warte_heartbeat(frist_s):
            return
        frist_min = round(frist_s / 60)
        gesendet = False
        while True:
            logger.error("start_waechter.loop_steht", frist_min=frist_min)
            if not gesendet:
                gesendet = await self._sende_gedrosselt(
                    TYP_LOOP_STEHT,
                    f"Gardena-Dienst: Entscheidungsschleife steht seit "
                    f"{frist_min}+ min (kein Heartbeat, Dienst laeuft). Keine "
                    f"Automatik, keine Watchdog-Pruefungen. Service-Logs "
                    f"pruefen, ggf. Dienst neu starten.",
                    throttle_s=LOOP_DROSSEL_S,
                )
            if await self._warte_heartbeat(frist_s):
                break
        logger.warning("start_waechter.loop_wieder_da")
        if gesendet:
            await self._sende(
                "Gardena-Dienst: Entscheidungsschleife laeuft wieder "
                "(Entwarnung)."
            )

    async def _warte_heartbeat(self, frist_s: float) -> bool:
        """Wartet auf einen Heartbeat und verbraucht ihn (die naechste
        Wachperiode braucht einen neuen)."""
        try:
            await asyncio.wait_for(self._heartbeat.wait(), timeout=frist_s)
        except asyncio.TimeoutError:
            return False
        self._heartbeat.clear()
        return True

    async def _sende_gedrosselt(
        self, typ: str, text: str, throttle_s: float | None = None,
    ) -> bool:
        jetzt = datetime.now()
        try:
            zuletzt = await self._speicher.hole_letzten_watchdog_push(
                typ, GLOBAL_ZONE_ID,
            )
        except Exception:
            # Drossel nicht lesbar: lieber ein Push zu viel als ein stiller Haenger.
            logger.exception("start_waechter.drossel_lesefehler")
            zuletzt = None
        drossel = self._throttle_s if throttle_s is None else throttle_s
        if zuletzt is not None and (jetzt - zuletzt).total_seconds() < drossel:
            logger.info("start_waechter.gedrosselt", zuletzt=str(zuletzt))
            return False
        if not await self._sende(text):
            return False
        try:
            await self._speicher.setze_watchdog_push(typ, GLOBAL_ZONE_ID, jetzt)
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
