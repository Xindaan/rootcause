"""Erkennung von Wetter-Ereignissen aus Vorhersagedaten.

Prueft periodisch auf Frost, Hitze und Starkregen und speichert
erkannte Ereignisse in der DB (dedupliziert pro Ereignis-Tag + Standort).
ML-relevant: Frost beeinflusst Bewaesserungsentscheidungen und Pflanzenstress.
"""

import re
from datetime import date, datetime, timedelta

import structlog

from bewaesserung.modelle import (
    WetterEreignis, WetterEreignisTyp, WetterStunde, WetterVorhersage,
)
from bewaesserung.speicher import Speicher

logger = structlog.get_logger()

# Schwellenwerte
FROST_SCHWELLE_C = 0.0
HITZE_SCHWELLE_C = 35.0
STARKREGEN_SCHWELLE_MM_3H = 15.0


def _ereignis_tag(typ: WetterEreignisTyp, beginn: datetime) -> date:
    """Tag, zu dem das Ereignis gehoert. Frost zaehlt von Mittag bis Mittag:
    eine Nacht ist EIN Ereignis, auch ueber Mitternacht."""
    if typ == WetterEreignisTyp.FROST:
        beginn += timedelta(hours=12)
    return beginn.date()


def _laeufe(stunden: list[WetterStunde]) -> list[list[WetterStunde]]:
    """Zerlegt in zusammenhaengende Laeufe. Das 12-h-Fenster sieht morgens
    schon den naechsten Abend; das ist ein anderes Ereignis."""
    laeufe: list[list[WetterStunde]] = []
    for s in stunden:
        if laeufe and s.zeitstempel - laeufe[-1][-1].zeitstempel <= timedelta(hours=1):
            laeufe[-1].append(s)
        else:
            laeufe.append([s])
    return laeufe


def _schaerfer(typ: WetterEreignisTyp, neu: str, alt: str) -> str:
    """Der Text mit dem extremeren Wert. Beim Verlaengern sieht das Fenster
    das schon vergangene Minimum nicht mehr."""
    werte = [re.search(r"-?\d+(?:\.\d+)?", t) for t in (neu, alt)]
    if not all(werte):
        return neu
    n, a = (float(w.group()) for w in werte)
    kaelter = typ == WetterEreignisTyp.FROST
    return neu if (n < a if kaelter else n > a) else alt


async def _melde(speicher: Speicher, neu: WetterEreignis) -> bool:
    """Speichert `neu`, ausser es ist schon erfasst. True = neu.

    T-0662: verglichen wird das Ereignis selbst, nicht der Tag der Erkennung.
    Das Fenster reicht 12 h voraus; dieselbe Frostnacht wurde sonst abends und
    nach Mitternacht je einmal gespeichert. Reicht die neue Erkennung weiter,
    waechst der vorhandene Eintrag mit -- die Wetterkarte blendet nach `ende`
    aus.
    """
    assert neu.beginn is not None and neu.ende is not None
    for alt in await speicher.hole_wetter_ereignisse(
        von=neu.zeitstempel - timedelta(hours=48), standort_id=neu.standort_id,
    ):
        if alt.typ != neu.typ or alt.beginn is None or alt.ende is None:
            continue
        # Nur Starkregen: ueber Mitternacht gilt derselbe Regen. Frost waechst
        # bei Dauerfrost sonst endlos in einem Eintrag weiter.
        ueberlappt = (
            neu.typ == WetterEreignisTyp.STARKREGEN
            and alt.beginn <= neu.ende and neu.beginn <= alt.ende
        )
        if ueberlappt or (
            _ereignis_tag(alt.typ, alt.beginn) == _ereignis_tag(neu.typ, neu.beginn)
        ):
            if neu.ende > alt.ende:
                await speicher.erweitere_wetter_ereignis(
                    alt, neu.ende, _schaerfer(neu.typ, neu.details, alt.details),
                )
            return False
    await speicher.speichere_wetter_ereignis(neu)
    return True


async def pruefe_wetter_ereignisse(
    vorhersage: WetterVorhersage,
    speicher: Speicher,
    standort_id: str,
    jetzt: datetime | None = None,
) -> list[WetterEreignis]:
    """Prueft eine Vorhersage auf relevante Wetter-Ereignisse.

    Pro Typ + Standort wird max. ein Ereignis pro Ereignis-Tag gespeichert
    (s. `_melde`). Gibt die neu erkannten Ereignisse zurueck.
    """
    jetzt = jetzt or datetime.now()
    naechste_12h = [
        s for s in vorhersage.stunden
        if jetzt <= s.zeitstempel <= jetzt + timedelta(hours=12)
    ]
    # Gate W1 B9: Stunden ohne Temperatur nehmen an Frost/Hitze nicht teil.
    mit_temp = [s for s in naechste_12h if s.temperatur is not None]

    if not naechste_12h:
        return []

    neue_ereignisse: list[WetterEreignis] = []

    # --- Frost ---
    frost_stunden = [s for s in mit_temp if s.temperatur < FROST_SCHWELLE_C]
    for lauf in _laeufe(frost_stunden):
        min_temp_stunde = min(lauf, key=lambda s: s.temperatur)
        ereignis = WetterEreignis(
            zeitstempel=jetzt,
            typ=WetterEreignisTyp.FROST,
            standort_id=standort_id,
            details=(
                f"Min {min_temp_stunde.temperatur:.1f}°C "
                f"um {min_temp_stunde.zeitstempel.strftime('%H:%M')}"
            ),
            beginn=lauf[0].zeitstempel,
            ende=lauf[-1].zeitstempel,
        )
        if await _melde(speicher, ereignis):
            neue_ereignisse.append(ereignis)
            logger.warning(
                "wetter.frost_erkannt",
                standort=standort_id,
                min_temp=min_temp_stunde.temperatur,
                beginn=lauf[0].zeitstempel.strftime("%H:%M"),
            )

    # --- Hitze ---
    hitze_stunden = [s for s in mit_temp if s.temperatur > HITZE_SCHWELLE_C]
    for lauf in _laeufe(hitze_stunden):
        max_temp_stunde = max(lauf, key=lambda s: s.temperatur)
        ereignis = WetterEreignis(
            zeitstempel=jetzt,
            typ=WetterEreignisTyp.HITZE,
            standort_id=standort_id,
            details=(
                f"Max {max_temp_stunde.temperatur:.1f}°C "
                f"um {max_temp_stunde.zeitstempel.strftime('%H:%M')}"
            ),
            beginn=lauf[0].zeitstempel,
            ende=lauf[-1].zeitstempel,
        )
        if await _melde(speicher, ereignis):
            neue_ereignisse.append(ereignis)
            logger.warning(
                "wetter.hitze_erkannt",
                standort=standort_id,
                max_temp=max_temp_stunde.temperatur,
            )

    # --- Starkregen (3h-Fenster) ---
    for i in range(len(naechste_12h) - 2):
        summe_3h = sum(
            naechste_12h[j].niederschlag_mm or 0.0 for j in range(i, i + 3)
        )
        if summe_3h >= STARKREGEN_SCHWELLE_MM_3H:
            ereignis = WetterEreignis(
                zeitstempel=jetzt,
                typ=WetterEreignisTyp.STARKREGEN,
                standort_id=standort_id,
                details=f"{summe_3h:.1f} mm in 3h ab {naechste_12h[i].zeitstempel.strftime('%H:%M')}",
                beginn=naechste_12h[i].zeitstempel,
                ende=naechste_12h[i + 2].zeitstempel,
            )
            if await _melde(speicher, ereignis):
                neue_ereignisse.append(ereignis)
                logger.warning(
                    "wetter.starkregen_erkannt",
                    standort=standort_id,
                    mm_3h=summe_3h,
                )
            break  # Nur ein Starkregen-Event pro Durchlauf

    return neue_ereignisse
