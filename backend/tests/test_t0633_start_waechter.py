"""T-0633: Start-Watchdog pusht, wenn nach dem Start kein Heartbeat kommt.

Verhalten, nicht Verdrahtung: Die Tests fahren den echten `StartWaechter`
mit kurzer Frist, einer Speicher-Attrappe (Drossel) und einer
Benachrichtiger-Attrappe (kein iMessage). Das Heartbeat-Signal kommt ueber
die echte `main.logge_zyklus_ende`, damit eine entfernte Kopplung auffaellt.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import bewaesserung
from bewaesserung import start_waechter
from bewaesserung.main import logge_zyklus_ende

assert Path(bewaesserung.__file__).resolve().parents[2] == (
    Path(__file__).resolve().parents[1]
), f"falscher Checkout importiert: {bewaesserung.__file__}"

FRIST_S = 0.05


class _Speicher:
    def __init__(self, zuletzt: datetime | None = None, lesefehler: bool = False):
        self.zuletzt = zuletzt
        self.lesefehler = lesefehler
        self.gesetzt: list[tuple] = []

    async def hole_letzten_watchdog_push(self, typ, zone_id):
        if self.lesefehler:
            raise RuntimeError("db weg")
        return self.zuletzt

    async def setze_watchdog_push(self, typ, zone_id, jetzt):
        self.gesetzt.append((typ, zone_id))


class _Benachrichtiger:
    def __init__(self, erfolg: bool = True):
        self.texte: list[str] = []
        self.versuche = 0
        self.erfolg = erfolg

    async def sende_text(self, empfaenger, text):
        self.versuche += 1
        if self.erfolg:
            self.texte.append(text)
        return self.erfolg


def _waechter(speicher=None, push=None, empfaenger="x@example.invalid"):
    return start_waechter.StartWaechter(
        speicher=speicher or _Speicher(), benachrichtiger=push or _Benachrichtiger(),
        empfaenger=empfaenger, frist_s=FRIST_S, throttle_s=24 * 3600,
    )


async def _bis(bedingung, timeout=2.0):
    ende = asyncio.get_running_loop().time() + timeout
    while not bedingung():
        assert asyncio.get_running_loop().time() < ende, "Bedingung nie erfuellt"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_kein_heartbeat_pusht_mit_startschritt_und_setzt_drossel():
    speicher, push = _Speicher(), _Benachrichtiger()
    w = _waechter(speicher, push)
    w.setze_phase("warte_auf_gardena")
    task = start_waechter.starte(w)
    try:
        await _bis(lambda: push.texte)
        assert "nicht angelaufen" in push.texte[0]
        assert "warte_auf_gardena" in push.texte[0]
        assert speicher.gesetzt == [(start_waechter.TYP_START_HAENGT, "_global")]
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_heartbeat_aus_dem_loop_entschaerft_den_waechter():
    push = _Benachrichtiger()
    w = _waechter(push=push)
    task = start_waechter.starte(w)
    try:
        # Der echte Heartbeat-Aufruf des Entscheidungsloops.
        logge_zyklus_ende(laufzeit_s=0.1, phasen=None)
        await asyncio.wait_for(task, timeout=1.0)
        await asyncio.sleep(FRIST_S * 2)
        assert push.texte == []
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_spaeter_heartbeat_nach_alarm_schickt_entwarnung():
    push = _Benachrichtiger()
    task = start_waechter.starte(_waechter(push=push))
    try:
        await _bis(lambda: push.texte)
        logge_zyklus_ende(laufzeit_s=0.1, phasen=None)
        await asyncio.wait_for(task, timeout=1.0)
        assert len(push.texte) == 2 and "Entwarnung" in push.texte[1]
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_drossel_unterdrueckt_zweiten_alarm_und_damit_die_entwarnung():
    speicher = _Speicher(zuletzt=datetime.now() - timedelta(hours=1))
    push = _Benachrichtiger()
    w = _waechter(speicher, push)
    task = start_waechter.starte(w)
    try:
        await asyncio.sleep(FRIST_S * 4)
        logge_zyklus_ende(laufzeit_s=0.1, phasen=None)
        await asyncio.wait_for(task, timeout=1.0)
        assert push.texte == [] and not w.alarm_gesendet
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_unlesbare_drossel_pusht_trotzdem():
    push = _Benachrichtiger()
    task = start_waechter.starte(_waechter(_Speicher(lesefehler=True), push))
    try:
        await _bis(lambda: push.texte)
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_beende_loest_registrierung_heartbeat_danach_ist_noop():
    w = _waechter()
    task = start_waechter.starte(w)
    await start_waechter.beende(task)
    assert task.cancelled()
    logge_zyklus_ende(laufzeit_s=0.1, phasen=None)   # darf nicht werfen
    assert start_waechter._aktiv is None


@pytest.mark.asyncio
async def test_gescheiterter_versand_wird_in_der_naechsten_frist_wiederholt():
    """Gate 08.12. B2: ein osascript-Fehler darf den Alarm nicht verschlucken."""
    speicher, push = _Speicher(), _Benachrichtiger(erfolg=False)
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        await _bis(lambda: push.versuche >= 1)
        assert speicher.gesetzt == []          # kein Erfolg -> Drossel bleibt offen
        push.erfolg = True
        await _bis(lambda: push.texte)
        assert push.versuche >= 2
        assert speicher.gesetzt == [(start_waechter.TYP_START_HAENGT, "_global")]
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_abgelaufene_drossel_fuehrt_im_selben_prozess_zum_alarm():
    """Gate 08.12. B1: gedrosselt beim ersten Fristablauf, Drossel laeuft
    spaeter ab, Start haengt weiter -> der Push kommt doch."""
    speicher = _Speicher(zuletzt=datetime.now() - timedelta(hours=1))
    push = _Benachrichtiger()
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        await asyncio.sleep(FRIST_S * 3)
        assert push.texte == []
        speicher.zuletzt = datetime.now() - timedelta(hours=25)
        await _bis(lambda: push.texte)
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_unerwarteter_fehler_wird_geloggt_statt_still_zu_enden():
    from structlog.testing import capture_logs

    class _Kaputt(_Speicher):
        async def hole_letzten_watchdog_push(self, typ, zone_id):
            from datetime import timezone
            return datetime.now(timezone.utc)   # aware vs naive -> TypeError

    with capture_logs() as logs:
        task = start_waechter.starte(_waechter(_Kaputt()))
        await asyncio.wait_for(task, timeout=1.0)
        await start_waechter.beende(task)
    assert any(e["event"] == "start_waechter.fehler" for e in logs)
