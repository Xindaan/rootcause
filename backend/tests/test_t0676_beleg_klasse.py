"""T-0676 d: Belegklasse einer `ventil_ereignis`-Zeile (nur lesend).

Werte aus der Live-DB vom 14.12.2026: Geraete-UUIDs, `sensor_heuristik`,
`gardena_web`, `backfill_app`, `manuell`, `aquabloom_solar`; dazu das
zeitgeschaetzte SCHLIESSEN des Orphan-Scans (T-0595) mit und ohne spaeteren
echten Close.
"""

from __future__ import annotations

import json

import pytest

from bewaesserung import speicher as sp

UUID = "3c5f1a2e-0000-4000-8000-0123456789ab:1"
ORPHAN = json.dumps([{"feld": "herkunft", "alt": None, "neu": sp.HERKUNFT_ORPHAN_ZEITBASIERT}])
ORPHAN_ERSETZT = json.dumps([
    {"feld": "herkunft", "alt": None, "neu": sp.HERKUNFT_ORPHAN_ZEITBASIERT},
    {"feld": "herkunft", "alt": sp.HERKUNFT_ORPHAN_ZEITBASIERT, "neu": sp.HERKUNFT_WS_CALLBACK},
])


@pytest.mark.parametrize(
    ("ventil_id", "log", "erwartet"),
    [
        (UUID, None, sp.BELEG_HARDWARE),
        (UUID, ORPHAN, sp.BELEG_HARDWARE_ZEITGESCHAETZT),
        (UUID, ORPHAN_ERSETZT, sp.BELEG_HARDWARE),
        ("sensor_heuristik", None, sp.BELEG_SENSOR_VERMUTUNG),
        # Platzhalter schlaegt Herkunft: auch ein Orphan-Vermerk macht aus
        # einer Sensor-Vermutung keinen Hardware-Beleg.
        ("sensor_heuristik", ORPHAN, sp.BELEG_SENSOR_VERMUTUNG),
        ("gardena_web", None, sp.BELEG_CLOUD_NACHTRAG),
        ("backfill_app", None, sp.BELEG_CLOUD_NACHTRAG),
        ("manuell", None, sp.BELEG_HAND_EINTRAG),
        ("aquabloom_solar", None, sp.BELEG_HAND_EINTRAG),
        ("", None, sp.BELEG_HAND_EINTRAG),
    ],
)
def test_beleg_klasse(ventil_id, log, erwartet):
    assert sp.beleg_klasse(ventil_id, log) == erwartet


# T-0676 V1: die Zweck-Regeln ersetzen verstreute Ausdruecke 1:1. Gegenprobe
# gegen die alten Ausdruecke ueber alle in der DB vorkommenden ventil_id-Formen
# (14.12.2026) plus leer/None.
DOMAENE = [UUID, "3c5f1a2e-0000-4000-8000-0123456789ab", "sensor_heuristik", "gardena_web",
           "backfill_app", "manuell", "aquabloom_solar", "", None]


@pytest.mark.parametrize("vid", DOMAENE)
def test_zweck_regeln_gleich_alten_ausdruecken(vid):
    assert sp.zaehlt_als_wasser(vid) == (vid != "sensor_heuristik")
    # alt response_features: `not vid or vid in {"", "manuell", "sensor_heuristik"}` -> ausgeschlossen
    assert sp.zaehlt_als_kanal_wasser(vid) == (not (not vid or vid in {"", "manuell", "sensor_heuristik"}))
    # alt api_server: `vid not in ("sensor_heuristik", "manuell")`; einzige Abweichung leer/None
    if vid:
        assert sp.zaehlt_als_kanal_wasser(vid) == (vid not in ("sensor_heuristik", "manuell"))
    assert sp.von_dhs_ersetzbar(vid) == (vid in ("sensor_heuristik", "gardena_web"))
