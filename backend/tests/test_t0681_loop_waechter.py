"""T-0681: der Waechter meldet eine stehende Entscheidungsschleife auch nach
dem Start (er laeuft als eigener Task, nicht in der Schleife).

Echter `StartWaechter` mit kurzen Fristen; Heartbeat ueber die echte
`main.logge_zyklus_ende`; Speicher- und Benachrichtiger-Attrappen.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from bewaesserung import start_waechter
from bewaesserung.main import logge_zyklus_ende

START_FRIST_S = 0.05
LOOP_FRIST_S = 0.1


class _Speicher:
    def __init__(self, zuletzt: dict | None = None):
        self.zuletzt = dict(zuletzt or {})
        self.gesetzt: list[str] = []

    async def hole_letzten_watchdog_push(self, typ, zone_id):
        return self.zuletzt.get(typ)

    async def setze_watchdog_push(self, typ, zone_id, jetzt):
        self.gesetzt.append(typ)
        self.zuletzt[typ] = jetzt


class _Push:
    def __init__(self):
        self.texte: list[str] = []

    async def sende_text(self, empfaenger, text):
        self.texte.append(text)
        return True


def _waechter(speicher=None, push=None, loop_frist_s=LOOP_FRIST_S):
    return start_waechter.StartWaechter(
        speicher=speicher or _Speicher(), benachrichtiger=push or _Push(),
        empfaenger="x@example.invalid", frist_s=START_FRIST_S,
        throttle_s=24 * 3600, loop_frist_s=loop_frist_s,
    )


def _hb():
    logge_zyklus_ende(laufzeit_s=0.1, phasen=None)


async def _bis(bedingung, timeout=2.0):
    ende = asyncio.get_running_loop().time() + timeout
    while not bedingung():
        assert asyncio.get_running_loop().time() < ende, "Bedingung nie erfuellt"
        await asyncio.sleep(0.01)


async def _takt(n: int, abstand: float):
    for _ in range(n):
        _hb()
        await asyncio.sleep(abstand)


@pytest.mark.asyncio
async def test_regelmaessiger_heartbeat_kein_push():
    push = _Push()
    task = start_waechter.starte(_waechter(push=push))
    try:
        await _takt(8, LOOP_FRIST_S / 2)
        assert push.texte == []
        assert not task.done()          # wacht weiter, endet nicht
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_loop_steht_nach_dem_start_push_mit_drossel():
    speicher, push = _Speicher(), _Push()
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        await _takt(2, LOOP_FRIST_S / 2)
        await _bis(lambda: push.texte)
        assert "steht seit" in push.texte[0]
        assert speicher.gesetzt == [start_waechter.TYP_LOOP_STEHT]
        await asyncio.sleep(LOOP_FRIST_S * 3)
        assert len(push.texte) == 1     # ein Alarm je Ausfall
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_loop_zurueck_entwarnung_und_erneute_wache():
    speicher, push = _Speicher(), _Push()
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        _hb()
        await _bis(lambda: push.texte)
        _hb()
        await _bis(lambda: len(push.texte) == 2)
        assert "Entwarnung" in push.texte[1]
        # Zweiter Ausfall: die Drossel (24 h) haelt den Alarm zurueck.
        await asyncio.sleep(LOOP_FRIST_S * 3)
        assert len(push.texte) == 2
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_drossel_getrennt_vom_start_alarm():
    """Ein Start-Alarm vor 1 h darf den Loop-Alarm nicht schlucken."""
    speicher = _Speicher({start_waechter.TYP_START_HAENGT: datetime.now() - timedelta(hours=1)})
    push = _Push()
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        _hb()
        await _bis(lambda: push.texte)
        assert "steht seit" in push.texte[0]
    finally:
        await start_waechter.beende(task)


@pytest.mark.asyncio
async def test_ohne_loop_frist_alter_ablauf_endet_beim_heartbeat():
    push = _Push()
    task = start_waechter.starte(_waechter(push=push, loop_frist_s=None))
    try:
        _hb()
        await asyncio.wait_for(task, timeout=1.0)
        assert push.texte == []
    finally:
        await start_waechter.beende(task)


def test_main_schaltet_die_laufende_wache_ein():
    """Verdrahtung: ohne loop_frist_s im Aufbau in main.py waere die Wache tot."""
    import inspect

    from bewaesserung import main

    quelle = inspect.getsource(main)
    assert "loop_frist_s=start_waechter.LOOP_FRIST_S" in quelle
    assert start_waechter.LOOP_FRIST_S == 30 * 60


@pytest.mark.asyncio
async def test_loop_drossel_kuerzer_als_start_drossel():
    """Gate B2: ein Loop-Alarm von vor 4 h haelt den naechsten nicht zurueck."""
    speicher = _Speicher({start_waechter.TYP_LOOP_STEHT: datetime.now() - timedelta(hours=4)})
    push = _Push()
    task = start_waechter.starte(_waechter(speicher, push))
    try:
        _hb()
        await _bis(lambda: push.texte)
        assert "steht seit" in push.texte[0]
    finally:
        await start_waechter.beende(task)
