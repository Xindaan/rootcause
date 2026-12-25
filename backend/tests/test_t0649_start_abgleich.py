"""T-0649: Abgleich offener Laeufe beim Start und Stopp in der Startphase.

Echter `GardenaClient` in echter Startreihenfolge: verbinden (REST-Modell),
dann `startup_check`, noch KEIN WebSocket und kein vorbelegter Status. Netz und
Hardware sind Attrappen, die DB liegt in tmp.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

import bewaesserung.gardena_client as gc
from bewaesserung import api_server, main
from bewaesserung.hahn_arbiter import HahnArbiter, Kanalprofil
from bewaesserung.modelle import Ausloser, VentilAktion, ZonenKonfig, ZonenModus
from bewaesserung.orphan_close_job import OrphanCloseJob
from bewaesserung.pre_soak import PreSoakManager
from bewaesserung.speicher import Speicher
from bewaesserung.ventil_sicherung import VentilSicherung
from test_pre_soak import VentilSicherungAttrappe
from test_t0610_at11_start_lauf import _GardenaAttrappe, start_lauf

DSWC = "dswc-0649"


class _KeinSchalten:
    """DSWC-Geraetemodell; Schaltbefehle sind im Test ein Fehler."""

    type = "SMART_IRRIGATION_CONTROL"
    name = "Strang"

    def __init__(self, aktivitaet):
        self.valves = {"v-1": {"id": "v-1", "name": "Bambus", "activity": aktivitaet}}


async def _verbundener_client(monkeypatch, geraete: dict) -> gc.GardenaClient:
    location = SimpleNamespace(name="Test", devices={})

    class _SmartSystem:
        def __init__(self, **kw):
            self.client = None
            self.locations = {}

        async def authenticate(self):
            pass

        async def update_locations(self):
            self.locations = {"loc": location}

        async def update_devices(self, loc):
            loc.devices.update(geraete)

    monkeypatch.setattr(gc, "SmartSystem", _SmartSystem)
    client = gc.GardenaClient("test", "test")
    await client._verbinden_einmal()
    return client


@pytest.mark.parametrize(
    ("aktivitaet", "states_danach", "schliessen"),
    [("CLOSED", 0, 1), ("MANUAL_WATERING", 1, 0), ("N/A", 1, 0), ("NEU_UNBEKANNT", 1, 0)],
)
async def test_startup_check_gleicht_vor_dem_websocket_ohne_warten_ab(
    tmp_path, monkeypatch, aktivitaet, states_danach, schliessen,
):
    client = await _verbundener_client(monkeypatch, {DSWC: _KeinSchalten(aktivitaet)})
    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        gestartet = datetime.now() - timedelta(minutes=10)
        await sp.setze_live_lauf_state(
            kanal=1, valve_id="v-1", geraet_id=DSWC, zone_ids=["bambus"],
            dauer_sekunden=3600, ausloser="manuell", gestartet_am=gestartet,
        )
        sicherung = VentilSicherung(
            client=client, speicher=sp, ventil_geraet_id=DSWC,
            kanal_zu_valve_id={1: "v-1"},
        )
        beginn = time.monotonic()
        await sicherung.startup_check()
        assert time.monotonic() - beginn < 5
        assert len(await sp.hole_live_lauf_states(DSWC)) == states_danach
        events = await sp.hole_ventil_ereignisse(
            "bambus", datetime.now() - timedelta(hours=1), datetime.now(),
        )
        zu = [e for e in events if e.aktion == VentilAktion.SCHLIESSEN]
        assert len(zu) == schliessen
        if schliessen:
            assert 590 <= zu[0].dauer_sekunden <= 610
    finally:
        await sp.schliessen()


async def test_startup_check_behaelt_lauf_ohne_valve_id(tmp_path, monkeypatch):
    """Einkanal-Geraet: der State traegt keine valve_id, der Status ist also
    nicht zuzuordnen. Unbekannt heisst nicht "zu"."""
    client = await _verbundener_client(monkeypatch, {"wc": SimpleNamespace(
        type="WATER_CONTROL", name="WC", valve_id="v-wc", valve_activity="MANUAL_WATERING",
    )})
    assert client.meldet_ventil_offen("v-wc")
    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        await sp.setze_live_lauf_state(
            kanal=1, valve_id=None, geraet_id="wc", zone_ids=["bambus"],
            dauer_sekunden=3600, ausloser="manuell",
            gestartet_am=datetime.now() - timedelta(minutes=10),
        )
        await VentilSicherung(
            client=client, speicher=sp, ventil_geraet_id="wc", kanal_zu_valve_id={},
        ).startup_check()
        assert len(await sp.hole_live_lauf_states("wc")) == 1
    finally:
        await sp.schliessen()


async def test_startup_check_bucht_abgelaufenen_lauf_zum_echten_laufende(
    tmp_path, monkeypatch,
):
    """Lauf endete, waehrend der Dienst aus war: Ende, Ausloeser und Gruppe
    kommen aus dem State, nicht vom Neustartzeitpunkt."""
    client = await _verbundener_client(monkeypatch, {DSWC: _KeinSchalten("CLOSED")})
    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        gestartet = datetime.now() - timedelta(hours=5)
        await sp.setze_live_lauf_state(
            kanal=1, valve_id="v-1", geraet_id=DSWC, zone_ids=["bambus"],
            dauer_sekunden=600, ausloser="automatik", gestartet_am=gestartet,
        )
        await VentilSicherung(
            client=client, speicher=sp, ventil_geraet_id=DSWC,
            kanal_zu_valve_id={1: "v-1"},
        ).startup_check()
        assert await sp.hole_live_lauf_states(DSWC) == []
        [zu] = await sp.hole_ventil_ereignisse(
            "bambus", gestartet, datetime.now() + timedelta(minutes=1),
        )
        assert zu.aktion == VentilAktion.SCHLIESSEN
        assert abs((zu.zeitstempel - gestartet).total_seconds() - 600) < 1
        assert (zu.dauer_sekunden, zu.ausloser) == (600, Ausloser.AUTOMATIK)
    finally:
        await sp.schliessen()


async def test_fremdlauf_ist_vor_der_pre_soak_recovery_bekannt(tmp_path, monkeypatch):
    """Ein Fremdlauf, den die DB nicht kennt, belegt den Hahn schon, wenn die
    Recovery eine faellige Hauptdose nachzieht (sonst oeffnet sie parallel)."""
    async with start_lauf(tmp_path, monkeypatch) as lauf:
        namen = lauf.namen()
        assert namen.index("replay_guard") < namen.index("ventilstand_abgleich")
        assert namen.index("ventilstand_abgleich") < namen.index("pre_soak_recover")

    # Wirkung des Abgleichs am echten Client: danach sieht der Arbiter ihn.
    client = await _verbundener_client(
        monkeypatch, {DSWC: _KeinSchalten("MANUAL_WATERING")},
    )
    client.registriere_zone_namen({"Bambus": "bambus"})
    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        job = OrphanCloseJob(sp, [ZonenKonfig(
            zone_id="bambus", name="Bambus", modus=ZonenModus.AUTOMATIK,
            ventil_kanal=1, ventil_geraet_id=DSWC,
        )])
        client.setze_reconnect_sync_callback(job.sync_aus_live_state)
        await client.gleiche_ventilstand_mit_db_ab()
        await client.gleiche_ventilstand_mit_db_ab()   # der des WS-Starts
        offen = await sp.hole_offene_ventil_kanaele(
            datetime.now() - timedelta(hours=1), datetime.now(),
        )
        assert [e["ventil_id"] for e in offen] == [f"{DSWC}:1"]
    finally:
        await sp.schliessen()


async def test_gescheiterter_abgleich_laesst_die_recovery_nichts_oeffnen(
    tmp_path, monkeypatch,
):
    """Gate N1: ohne Abgleich ist ein Fremdlauf unsichtbar. Die Recovery laedt
    die Sequenz, die faellige Hauptdose startet erst der regulaere Ticker."""
    client = await _verbundener_client(monkeypatch, {DSWC: _KeinSchalten("CLOSED")})
    assert await client.gleiche_ventilstand_mit_db_ab() is True

    async def _wirft(_):
        raise RuntimeError("DB gesperrt")
    client.setze_reconnect_sync_callback(_wirft)
    assert await client.gleiche_ventilstand_mit_db_ab() is False

    for gelingt in (True, False):
        with monkeypatch.context() as m:
            m.setattr(_GardenaAttrappe, "abgleich_gelingt", gelingt)
            ordner = tmp_path / str(gelingt)
            ordner.mkdir()
            async with start_lauf(ordner, m) as lauf:
                assert lauf.ereignisse("pre_soak_recover")[0][3] is gelingt

    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        start = datetime.now() - timedelta(minutes=40)
        await sp.setze_pre_soak_state(
            zone_id="bambus", kanal=1, zone_ids_kanal=["bambus"], pre_soak_s=300,
            pause_s=1800, haupt_s=3600, gestartet_am=start, phase="pause",
        )
        sicherung = VentilSicherungAttrappe()
        manager = PreSoakManager(sicherung, sp)
        assert await manager.recover_aus_db(sofort_ticken=False) == 1
        assert sicherung.bewaessere_aufrufe == []
        await manager.tick(datetime.now())
        assert len(sicherung.bewaessere_aufrufe) == 1
    finally:
        await sp.schliessen()


@pytest.mark.parametrize(("vorher", "verankert"), [(None, True), ("CLOSED", False)])
async def test_fremdstart_vor_der_ersten_ws_meldung_ist_verankert(
    monkeypatch, vorher, verankert,
):
    """Modell sagt zu, die ERSTE WS-Meldung im Guard-Fenster sagt offen: der
    Lauf laeuft. Nach einer WS-Meldung gilt dieselbe Folge als Replay (T-0306)."""
    client = await _verbundener_client(monkeypatch, {DSWC: _KeinSchalten("CLOSED")})
    client._replay_guard_bis = datetime.now() + timedelta(seconds=60)
    if vorher:
        client._verarbeite_ventil_update("v-1", "Bambus", vorher, "Strang")
    client._verarbeite_ventil_update("v-1", "Bambus", "MANUAL_WATERING", "Strang")
    assert ("v-1" in client.offene_valves()) is verankert


STOPP_ROUTEN = [
    "/api/notfall-stopp", "/api/ventil/manuell-stop", "/api/ventil/pre-soak-stop",
]


@pytest.mark.parametrize("pfad", STOPP_ROUTEN)
async def test_stopp_in_der_startphase(monkeypatch, pfad):
    """Vor der Bereitschaft klare 503 mit Ausweg, danach laeuft die Route;
    ein Start bleibt in der ganzen Startphase gesperrt."""
    monkeypatch.setattr(api_server, "_laufzeit", api_server.Laufzeit(
        konfig=SimpleNamespace(zonen=[], notfall_kanal_sperre_aktiv=True),
    ))
    monkeypatch.setattr(api_server.app.state, "gardena_startphase", True, raising=False)
    monkeypatch.setattr(api_server.app.state, "gardena_stopp_bereit", False, raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_server.app), base_url="http://localhost",
    ) as api:
        r = await api.post(pfad, json={"zone_id": "x"})
        assert r.status_code == 503
        assert "Gardena-App stoppen" in r.json()["detail"]
        api_server.app.state.gardena_stopp_bereit = True
        r = await api.post(pfad, json={"zone_id": "x"})
        assert r.status_code == 200 and r.json()["fehler"]
        assert (await api.post("/api/ventil/manuell-start", json={})).status_code == 503


async def test_stopp_ist_bereit_bevor_fyta_startet(tmp_path, monkeypatch):
    """FYTA-Login haengt an Netz-Timeouts: die Stopp-Routen duerfen nicht
    darauf warten, aber erst nach der Pre-Soak-Recovery oeffnen."""
    gesehen = {}
    echt_fyta, echt_recovery = main._starte_fyta, main._pre_soak_recovery

    async def fyta(*a, **kw):
        gesehen["fyta"] = (
            api_server.app.state.gardena_stopp_bereit,
            api_server.app.state.gardena_startphase,
            bool(api_server._laufzeit.ventil_sicherungen),
        )
        return await echt_fyta(*a, **kw)

    async def recovery(*a, **kw):
        await echt_recovery(*a, **kw)
        gesehen["recovery_ende"] = api_server.app.state.gardena_stopp_bereit

    monkeypatch.setattr(main, "_starte_fyta", fyta)
    monkeypatch.setattr(main, "_pre_soak_recovery", recovery)
    async with start_lauf(tmp_path, monkeypatch):
        pass
    assert gesehen == {"fyta": (True, True, True), "recovery_ende": False}


async def test_ohne_abgleich_startet_keine_exklusive_zone(tmp_path, monkeypatch):
    """T-0667 (Gate): scheitert jeder Abgleich, bleibt der Fremdlauf auf Kanal 1
    unsichtbar. Der Arbiter haelt die exklusive Zone zurueck und holt den
    Abgleich selbst nach, ohne auf einen WS-Reconnect zu warten."""
    client = await _verbundener_client(
        monkeypatch, {DSWC: _KeinSchalten("MANUAL_WATERING")},
    )
    client.registriere_zone_namen({"Bambus": "bambus"})
    sp = Speicher(str(tmp_path / "t.db"))
    await sp.verbinden()
    try:
        job = OrphanCloseJob(sp, [ZonenKonfig(
            zone_id="bambus", name="Bambus", modus=ZonenModus.AUTOMATIK,
            ventil_kanal=1, ventil_geraet_id=DSWC,
        )])
        kaputt = True

        async def _sync(live_state):
            if kaputt:
                raise RuntimeError("unlesbare Zeile")
            await asyncio.sleep(0)
            return await job.sync_aus_live_state(live_state)

        client.setze_reconnect_sync_callback(_sync)
        arbiter = HahnArbiter(
            speicher=sp, cluster_max_lpm={},
            kanalprofile={
                (DSWC, 2): Kanalprofil(zone_ids=("hecke",), exklusiv=True),
                (DSWC, 3): Kanalprofil(zone_ids=("tropf",)),
            },
            abgleich_pruefer=client.ventilstand_abgeglichen,
        )
        for _ in range(2):   # vor dem WS und beim WS-Start
            assert await client.gleiche_ventilstand_mit_db_ab() is False
        e = await arbiter.pruefe(DSWC, 2)
        assert not e.erlaubt and "Abgleich" in e.grund
        assert arbiter.wartezustand("hecke") is not None   # sieht der Watchdog
        assert (await arbiter.pruefe(DSWC, 3)).erlaubt     # wie bei DB-Fehler

        kaputt = False
        # Zwei Anfragen zugleich: ein Nachtrag, nicht zwei.
        for e in await asyncio.gather(arbiter.pruefe(DSWC, 2), arbiter.pruefe(DSWC, 2)):
            assert not e.erlaubt and e.aktive_zonen == ("bambus",)
        events = await sp.hole_ventil_ereignisse(
            "bambus", datetime.now() - timedelta(hours=1),
            datetime.now() + timedelta(minutes=1),
        )
        assert [x.aktion for x in events] == [VentilAktion.OEFFNEN]

        # Scheitert ein spaeterer Reconnect-Abgleich, gilt dasselbe wieder.
        kaputt = True
        await client.gleiche_ventilstand_mit_db_ab()
        assert "Abgleich" in (await arbiter.pruefe(DSWC, 2)).grund
    finally:
        await sp.schliessen()


async def test_dienst_verdrahtet_den_abgleich_am_arbiter(tmp_path, monkeypatch):
    async with start_lauf(tmp_path, monkeypatch):
        [sicherung, *_] = api_server._laufzeit.ventil_sicherungen.values()
        arbiter = sicherung._hahn_arbiter
        monkeypatch.setattr(_GardenaAttrappe, "abgleich_gelingt", False)
        _, unvollstaendig = await arbiter._aktive_kanaele(
            datetime.now(), ausser=("keins", 0),
        )
        assert unvollstaendig
