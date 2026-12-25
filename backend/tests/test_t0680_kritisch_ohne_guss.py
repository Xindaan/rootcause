"""T-0680: Push "Zone unter kritisch, Automatik giesst nicht".

Je Grenze ein Test, der genau sie prueft (Negativproben im Commit-Bericht).
Temporaere Test-DB, Sender-Attrappe; es wird nichts versendet.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from bewaesserung.modelle import (
    Ausloser,
    AutomatikSperrfenster,
    BewaesserungsEntscheidung,
    BlockerTyp,
    DatenQuelle,
    EntscheidungsScope,
    SensorMessung,
    VentilAktion,
    VentilEreignis,
    WatchdogKonfig,
    WatchdogQuittung,
    ZonenKonfig,
    ZonenModus,
)
from bewaesserung.speicher import Speicher
from bewaesserung.watchdog import TYP_KRITISCH_OHNE_GUSS, WatchdogJob


def _run(coro):
    return asyncio.run(coro)


JETZT = datetime(2027, 6, 15, 12, 0)
LEAD = "gardena-hecke-lead"


@pytest.fixture
def speicher(tmp_path):
    s = Speicher(str(tmp_path / "kritisch.db"))
    _run(s.verbinden())
    try:
        yield s
    finally:
        _run(s.schliessen())


class _SenderAttrappe:
    def __init__(self):
        self.gesendet: list[tuple[str, str]] = []

    async def sende_text(self, empfaenger: str, text: str) -> bool:
        self.gesendet.append((empfaenger, text))
        return True


def _zonen(scharf: bool = True, trigger_ausschluss: bool = False) -> list[ZonenKonfig]:
    return [
        ZonenKonfig(
            zone_id="hecke", name="Hecke", aggregat_lead_geraet=LEAD,
            modus=ZonenModus.AUTOMATIK if scharf else ZonenModus.MONITORING,
            ventil_kanal=2, auto_loop_opt_in=scharf, feuchte_kritisch=20.0,
            kanal_trigger_ausschluss=trigger_ausschluss,
        ),
    ]


def _job(sender, speicher, *, zonen=None, sperrfenster=None,
         quittiert=None) -> WatchdogJob:
    return WatchdogJob(
        speicher=speicher,
        benachrichtiger=sender,
        konfig=WatchdogKonfig(
            aktiv=True, empfaenger="+49test", throttle_stunden=24,
            quittiert=quittiert or [],
        ),
        zonen=zonen or _zonen(),
        gardena_zone_ids=[],
        sperrfenster=sperrfenster,
    )


def _reihe(speicher, von, bis, feuchte, *, schritt_h=0.5):
    async def _go():
        t = von
        while t <= bis:
            await speicher.speichere_messung(SensorMessung(
                zeitstempel=t, zone_id="hecke", geraet_id=LEAD,
                boden_feuchte=feuchte, boden_temperatur=15.0,
                quelle=DatenQuelle.GARDENA,
            ))
            t += timedelta(hours=schritt_h)
    _run(_go())


def _trocken(speicher, stunden=4.0, feuchte=14.0, ende=JETZT - timedelta(minutes=10)):
    _reihe(speicher, ende - timedelta(hours=stunden), ende, feuchte)


def _entscheidung(speicher, *, soll=False, blocker=BlockerTyp.BUDGET_ERSCHOEPFT,
                  begruendung="Kanal 2: Tagesbudget erschoepft",
                  zeit=JETZT - timedelta(minutes=5)):
    _run(speicher.speichere_entscheidung(BewaesserungsEntscheidung(
        zeitstempel=zeit, zone_id="hecke", soll_bewaessern=soll,
        begruendung=begruendung, blocker_typ=None if soll else blocker,
        scope=EntscheidungsScope.KANAL, scope_ref="2",
    )))


def _tick(job, jetzt=JETZT) -> int:
    return _run(job.pruefe_und_sende_wenn_faellig(jetzt))["gesendet"]


# --- Positivtest ---------------------------------------------------------

def test_unter_kritisch_mit_blocker_genau_ein_push(speicher):
    _trocken(speicher)
    _entscheidung(speicher)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert sender.gesendet == [(
        "+49test",
        "Watchdog: Hecke seit mind. 3 h unter kritisch (14 % < 20 %, "
        "Messwert 15.06. 11:50), seit 4 h kein Wasser. "
        "Letzte Entscheidung: Kanal 2: Tagesbudget erschoepft",
    )]


def test_giessen_ohne_ventillauf_eigener_text(speicher):
    _trocken(speicher)
    _entscheidung(speicher, soll=True, begruendung="Kanal 2: giessen 20 min")
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert "wollte gießen, es öffnete aber kein Ventil" in sender.gesendet[0][1]


def test_ohne_entscheidung_meldet_loop_still(speicher):
    _trocken(speicher)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert "Kein Eintrag im Entscheidungsprotokoll" in sender.gesendet[0][1]


# --- Grenzen -------------------------------------------------------------

def test_erst_2h_unter_kritisch_kein_push(speicher):
    _reihe(speicher, JETZT - timedelta(hours=6), JETZT - timedelta(hours=2, minutes=30), 30.0)
    _trocken(speicher, stunden=2.0)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 0


def test_genau_auf_kritisch_kein_push(speicher):
    _trocken(speicher, feuchte=20.0)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 0


def test_echtes_wasser_im_fenster_kein_push(speicher):
    _trocken(speicher)
    _run(speicher.speichere_ventil_ereignis(VentilEreignis(
        zeitstempel=JETZT - timedelta(hours=2), zone_id="hecke",
        ventil_id="ventil-2", aktion=VentilAktion.OEFFNEN,
        ausloser=Ausloser.AUTOMATIK,
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 0


def test_unbekanntes_ventilereignis_zaehlt_nicht_als_guss(speicher):
    _trocken(speicher)
    _run(speicher.speichere_ventil_ereignis(VentilEreignis(
        zeitstempel=JETZT - timedelta(hours=2), zone_id="hecke",
        ventil_id="sensor_heuristik", aktion=VentilAktion.OEFFNEN,
        ausloser=Ausloser.UNBEKANNT,
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1


def test_im_sperrfenster_kein_push(speicher):
    _trocken(speicher)
    sperre = [AutomatikSperrfenster(
        von=JETZT - timedelta(days=1), bis=JETZT + timedelta(days=1),
        grund="Test",
    )]
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher, sperrfenster=sperre)) == 0


def test_nicht_scharfe_zone_kein_push(speicher):
    _trocken(speicher)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher, zonen=_zonen(scharf=False))) == 0


def test_zone_ohne_kanal_trigger_kein_push(speicher):
    """bambuswald-Fall (T-0337): die Zone treibt den Kanal nicht, ein
    niedriger Wert ist dort erwartet (Replay Saison 2026: 13 Fehlmeldungen)."""
    _trocken(speicher)
    sender = _SenderAttrappe()
    job = _job(sender, speicher, zonen=_zonen(trigger_ausschluss=True))
    assert _tick(job) == 0


def test_drossel_24h_je_zone(speicher):
    _trocken(speicher, stunden=40.0, ende=JETZT + timedelta(hours=26))
    sender = _SenderAttrappe()
    job = _job(sender, speicher)
    assert _tick(job) == 1
    assert _tick(job, JETZT + timedelta(hours=2)) == 0
    assert _tick(job, JETZT + timedelta(hours=25)) == 1


def test_nicht_quittierbar():
    """Sicherheitsmeldung: eine Quittung wird schon beim Config-Laden
    abgelehnt (QUITTIERBARE_WATCHDOG_TYPEN)."""
    with pytest.raises(ValueError, match="nicht quittierbar"):
        WatchdogQuittung(
            typ=TYP_KRITISCH_OHNE_GUSS, ziel="hecke", grund="Test",
            seit=JETZT.date(),
        )


def test_frost_im_nachlauf_kein_push(speicher):
    """Gefrorener Boden liest trocken (T-0636): Fruehjahrsfrost unterdrueckt."""
    _trocken(speicher)
    _run(speicher.speichere_messung(SensorMessung(
        zeitstempel=JETZT - timedelta(hours=8), zone_id="hecke", geraet_id=LEAD,
        boden_feuchte=14.0, boden_temperatur=0.5, quelle=DatenQuelle.GARDENA,
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 0


def test_kanalzeile_vor_juengerer_zonenzeile(speicher):
    _trocken(speicher)
    _entscheidung(speicher, zeit=JETZT - timedelta(minutes=20))
    _run(speicher.speichere_entscheidung(BewaesserungsEntscheidung(
        zeitstempel=JETZT - timedelta(minutes=5), zone_id="hecke",
        soll_bewaessern=False, begruendung="Zone: Kanal entscheidet",
        blocker_typ=BlockerTyp.KANAL_ENTSCHEIDET,
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert sender.gesendet[0][1].endswith(
        "Letzte Entscheidung: Kanal 2: Tagesbudget erschoepft")


# --- Gate-Runde 1 --------------------------------------------------------

def test_zweite_zone_am_kanal_findet_kanalzeile_der_ersten(speicher):
    """Befund 1: die Kanalzeile steht unter der ersten Zone des Kanals
    (bambuswald), geprueft wird die zweite (yogaraum)."""
    zonen = [
        ZonenKonfig(zone_id="erste", name="Erste", modus=ZonenModus.AUTOMATIK,
                    ventil_kanal=2, auto_loop_opt_in=True,
                    kanal_trigger_ausschluss=True),
        ZonenKonfig(zone_id="hecke", name="Hecke", aggregat_lead_geraet=LEAD,
                    modus=ZonenModus.AUTOMATIK, ventil_kanal=2,
                    auto_loop_opt_in=True, feuchte_kritisch=20.0),
    ]
    _trocken(speicher)
    _run(speicher.speichere_entscheidung(BewaesserungsEntscheidung(
        zeitstempel=JETZT - timedelta(minutes=20), zone_id="erste",
        soll_bewaessern=False, begruendung="Kanal 2: Tagesbudget erschoepft",
        blocker_typ=BlockerTyp.BUDGET_ERSCHOEPFT,
        scope=EntscheidungsScope.KANAL, scope_ref="2",
    )))
    _run(speicher.speichere_entscheidung(BewaesserungsEntscheidung(
        zeitstempel=JETZT - timedelta(minutes=5), zone_id="hecke",
        soll_bewaessern=True, begruendung="Zone: unter Schwelle",
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher, zonen=zonen)) == 1
    assert sender.gesendet[0][1].endswith(
        "Letzte Entscheidung: Kanal 2: Tagesbudget erschoepft")


def test_guss_vor_mehr_als_4h_zaehlt_nicht(speicher):
    """Befund 5: Obergrenze des Guss-Fensters."""
    _trocken(speicher)
    _run(speicher.speichere_ventil_ereignis(VentilEreignis(
        zeitstempel=JETZT - timedelta(hours=4, minutes=10), zone_id="hecke",
        ventil_id="ventil-2", aktion=VentilAktion.OEFFNEN,
        ausloser=Ausloser.AUTOMATIK,
    )))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1


def test_entscheidung_aelter_als_3h_gilt_als_kein_eintrag(speicher):
    """Befund 5: Obergrenze des Entscheidungsfensters."""
    _trocken(speicher)
    _entscheidung(speicher, zeit=JETZT - timedelta(hours=3, minutes=10))
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert "Kein Eintrag im Entscheidungsprotokoll" in sender.gesendet[0][1]


def test_null_prozent_mit_kontaktverlust_hinweis(speicher):
    """Befund 4."""
    _trocken(speicher, feuchte=0.0)
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher)) == 1
    assert sender.gesendet[0][1].endswith(
        "Achtung: 0 % kann Kontaktverlust sein, Sensor prüfen.")


def test_kurz_nach_sperrfenster_ende_still_danach_push(speicher):
    """Befund 6: der Rueckblick darf nicht in die Sperrzeit reichen."""
    _trocken(speicher, stunden=8.0)
    sperre = [AutomatikSperrfenster(
        von=JETZT - timedelta(days=30), bis=JETZT - timedelta(hours=3),
        grund="Test",
    )]
    sender = _SenderAttrappe()
    assert _tick(_job(sender, speicher, sperrfenster=sperre)) == 0
    sperre2 = [AutomatikSperrfenster(
        von=JETZT - timedelta(days=30), bis=JETZT - timedelta(hours=4, minutes=1),
        grund="Test",
    )]
    assert _tick(_job(sender, speicher, sperrfenster=sperre2)) == 1
