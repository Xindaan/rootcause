"""T-0111 / T-0116 / T-0336: Pre-Soak-Sequenz als loop-getriebene State-Machine.

User-Praxis 29.04.: kurze Vorwaesserung (5 min) -> Pause (~30 min) -> Hauptdose
(60-90 min). Boden vorbenetzen, damit der Hauptpuls weniger Tiefensickerung
verursacht und (Mikrodrip) Hydrophobie bricht.

**Architektur (T-0336):** KEIN langlebiger `asyncio.sleep`-Task mehr. Eine
Sequenz ist ein persistierter State (`pre_soak_state`, DB) plus Wall-Clock. Die
Phasen-Uebergaenge treibt `tick(jetzt)` -- aufgerufen vom Entscheidungsloop
(5-min-Takt, `asyncio.wait_for`-getimt, wake-sicher) UND einmalig von `starte()`
(Puls sofort). Vorteile:
  - **Sleep-fest**: ein `asyncio.sleep` in der Pause wuerde einen Laptop-Sleep
    nicht zuverlaessig ueberleben (vgl. T-0331 eingefrorener call_later) -> die
    Hauptdose koennte nie feuern. Der wake-sichere Loop-Tick zieht den faelligen
    Uebergang per Wall-Clock nach.
  - **Eine Wahrheit**: DB-State + Wall-Clock, kein zweiter Treiber.
  - **Recovery == Normalbetrieb**: Restart und Sleep-Wake sind derselbe Pfad
    (`tick` macht den faelligen Uebergang). `recover_aus_db` laedt nur den DB-
    State zurueck in den Speicher und tickt.

Die Ventil-Schliesszeit bleibt cloud-genau (Cloud-Override schliesst Puls/Haupt
nach gesetzter Dauer); nur der Phasen-START ist auf den Tick-Takt genau.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import structlog

from bewaesserung.kanal_zustand import (
    PRE_SOAK_END_PHASEN,
    pre_soak_ende_s,
    pre_soak_puls_s,
)
from bewaesserung.modelle import Ausloser, verstrichen_s
from bewaesserung.speicher import Speicher
from bewaesserung.ventil_sicherung import VentilSicherung

logger = structlog.get_logger()

# Phasen-Rang fuer den idempotenten Fortschritts-Check (tick darf eine Phase nie
# zurueckdrehen und keine schon erreichte Phase erneut starten).
# T-0437: "haupt_pause" (Soak-Pause ZWISCHEN zwei Haupt-Pulsen) bekommt den
# gleichen Rang wie "haupt". Der Rang darf nicht sinken, sonst wuerden die
# spaeteren Zweige die Phase auf "pause" zuruecksetzen oder gar den
# Pre-Soak-Puls erneut starten (`_PHASE_RANG.get(..., 0)` faellt sonst auf 0).
# Die Idempotenz der Haupt-Pulse haengt an `haupt_pulse_gestartet`, nicht am Rang.
_PHASE_RANG = {"neu": 0, "pre_soak": 1, "pause": 2, "haupt": 3, "haupt_pause": 3}
# T-0447: Definition liegt in `kanal_zustand`, weil der Kanal-Zustands-Check
# dieselben Endphasen kennen muss. Alias, damit die Aufrufstellen hier
# unveraendert lesbar bleiben.
_END_PHASEN = PRE_SOAK_END_PHASEN

# T-0344: Wie lange nach ihrem Sollzeitpunkt eine noch nicht gelaufene
# Hauptdose vom Tick nachgezogen werden darf. Deckt ab, dass das
# Hauptdose-Fenster kuerzer als der Loop-Tick ist (haupt_s < Tick -> Tick
# springt drueber, fertig schluckt die Dose) oder ein Laptop-Sleep es
# uebersprang. Groesser als ein Tick-Intervall, aber begrenzt: bei groesserer
# Verspaetung ist die Vorbenetzung verpufft -> kein echter Pre-Soak mehr, dann
# als fehler markieren statt eine veraltete Dose zu feuern.
#
# T-0550 (27.08.2026): **flach statt an der Dosislaenge haengend.** Die Formel
# lautete `start_s + haupt_puls_s + 600`. Damit war die erlaubte Verspaetung
# eine Funktion der geplanten Dosis -- fuer bambuswald 3000 s bei Stufe 45 und
# 4800 s bei Stufe 75, also das 1,60-fache. In einem randomisierten Dosis-Test
# haengt so die Ausfallwahrscheinlichkeit an der BEHANDLUNG: kurze Stufen
# brechen strukturell haeufiger ab und fehlen danach in den Daten. Genau das
# ist in T-0535 eingetreten (beide Abbrueche bei 45 und 60, keiner bei 75).
#
# Der Wert 3600 ist an 143 realen Sequenzen seit 01.07. gewaehlt, nicht
# geschaetzt. Gemessene Verspaetung der Hauptdose gegenueber ihrem
# Sollzeitpunkt: 90 % unter 60 s, 95 % unter 300 s, 99 % unter 1800 s,
# Maximum 3076 s. Gegenrechnung, wie viele dieser 143 Laeufe eine Variante
# abgebrochen haette:
#
#     heute (dosisabhaengig, 3000-4800 s)   0
#     flach  600 s                          7
#     flach 1800 s                          1
#     flach 3600 s                          0
#
# 3600 liegt INNERHALB der bisherigen Spanne -- fuer die langen Stufen also
# strenger als vorher, fuer die kurzen grosszuegiger. Die Aenderung glaettet,
# sie verschiebt nicht.
#
# **Ehrlich offen:** der Absatz oben begruendet die Grenze physikalisch mit der
# verpuffenden Vorbenetzung, und eine Stunde passt dazu schlecht. Nur war die
# Zahl auch vorher nicht physikalisch begruendet, sondern ein Nebenprodukt der
# Dosislaenge (Stufe 75 lag bereits bei 4800 s). Wie lange die Vorbenetzung
# wirklich traegt, ist ungemessen; zeigt eine solche Messung, dass sie nach
# ~20 min weg ist, gehoert hier 1800 hin.
#
# T-0553 (29.08.2026, Maintainers Einwand): **3600 waren zu viel, weil die Groesse
# falsch herum gedacht war.** Gemessen wird die Verspaetung gegenueber dem
# SOLL-START der Hauptdose. Interessant ist aber das ALTER DES PRE-SOAK, denn
# genau dessen Vorbenetzung soll die Hauptdose nutzen. Zwischen Pre-Soak-Ende
# und Soll-Start liegen bei allen Zonen 20 min (`pause_min` 25 minus
# `pre_soak_min` 5); ein Fenster von 3600 erlaubte also einen **80 Minuten
# alten** Pre-Soak. Das ist keine Vorbenetzung mehr.
#
# Der Anlass: wird eine Mikrodrip-Sequenz von einer Zeitfenster-Zone
# verdraengt (T-0552), muss sie hinterher komplett neu ansetzen, Pre-Soak
# eingeschlossen. Das passiert nur, wenn die alte Sequenz vorher SCHEITERT.
# Bei 3600 haing das am Zufall: waldblumenhain belegt den Hahn im Median
# 95 min, aber in 2 von 19 Sequenzen unter 60 min -- dann waere die alte
# Hauptdose mit totem Pre-Soak doch noch gefeuert.
#
# 1200 s ergibt ein maximales Pre-Soak-Alter von 20 + 20 = 40 min, also das
# Doppelte der konstruierten Einsickerzeit. Kosten an denselben 143 Sequenzen
# wie oben: 4 statt 0 Abbrueche (2,8 %). **Diese vier sind kein Verlust,
# sondern der Zweck** -- sie setzen mit frischem Pre-Soak neu an, statt eine
# alte Dose zu feuern.
#
# Die T-0550-Eigenschaft bleibt unberuehrt: der Wert ist weiterhin flach und
# haengt nicht an der Dosislaenge.
_HAUPT_NACHZUG_FENSTER_S = 1200

# Loop-Tick des Entscheidungsloops. Untergrenze fuer das Nachzug-Fenster: waere
# es kleiner, koennte ein Tick ueber das gesamte Fenster springen und `fertig`
# wuerde die Dose schlucken -- der Fall, gegen den T-0344 gebaut wurde. Steht
# hier als Klemme, damit ein spaeter gesenkter Wert das nicht still kaputt
# macht.
_LOOP_TICK_S = 300
# T-0363: Wenn die Hauptdose nach erfolgreichem Puls transient nicht startet
# (API/DNS/Netz), nicht sofort endgueltig fehlschlagen. Innerhalb der
# Nachzug-Toleranz retryt der Ticker in kurzem Abstand.
_HAUPT_RETRY_INTERVAL_S = 60
# T-0594: Fehlertext, mit dem eine AUTOMATIK-Sequenz endet, wenn die
# Scharfschaltung (ventilsteuerung_aktiv + ist_auto_loop_zone) nicht mehr gilt.
AUTOMATIK_ABGESCHALTET = "Automatik abgeschaltet"
# T-0618 (T-0610 LI-9, Text): Anfang des Fehlertexts einer Sequenz, die ihre
# Hauptdose verloren hat, weil eine Zeitfenster-Zone sie am Hahn verdraengt
# hat (`HahnArbiter`, Fenster-Vorrang T-0552/T-0598). Vorher endete sie mit
# "Tick/Sleep > Toleranz" -- eine falsche Ursache.
HAUPTDOSE_VERDRAENGT = "Hauptdose verdraengt"


@dataclass
class PreSoakLauf:
    """In-Memory-State einer laufenden Pre-Soak-Sequenz."""
    zone_id: str
    kanal: int
    zone_ids_kanal: list[str]
    pre_soak_s: int
    pause_s: int
    haupt_s: int
    gestartet_am: datetime
    # neu = noch nichts gestartet; pre_soak/pause/haupt = hoechste erreichte
    # Stufe; fertig/fehler/stop_fehler = Endzustand.
    phase: str = "neu"
    # T-0335: gemeinsame Lauf-Gruppe fuer Puls + Haupt -> Giess-Historie
    # gruppiert beide bewaessere()-Phasen zu EINEM Pre-Soak-Lauf.
    lauf_gruppe: str = ""
    # T-0343: Ausloser des Laufs (MANUELL = Dashboard, AUTOMATIK = Auto-Loop).
    # Wird an bewaessere() durchgereicht, damit Auto-Pre-Soaks nicht faelschlich
    # als "manuell" geloggt werden.
    ausloser: Ausloser = Ausloser.MANUELL
    fehler: str | None = None
    letzter_haupt_fehler_am: datetime | None = None
    # T-0437: Cycle-and-Soak. `haupt_pulse` teilt `haupt_s` in n gleich lange
    # Pulse AUF (Gesamt-Wassermenge unveraendert), dazwischen `haupt_pause_s`
    # Einsickerzeit. Defaults 1/0 = bisheriges Verhalten (ein Lauf am Stueck).
    # `haupt_pulse_gestartet` ist der Idempotenz-Zaehler: der Tick startet
    # Puls i nur, wenn er noch nicht gestartet wurde. Er ersetzt fuer die
    # Haupt-Phase den `_PHASE_RANG`-Vergleich, weil die Phase zwischen
    # "haupt" und "haupt_pause" hin und her geht und der Rang dabei sinken
    # wuerde.
    haupt_pulse: int = 1
    haupt_pause_s: int = 0
    haupt_pulse_gestartet: int = 0

    @property
    def haupt_puls_s(self) -> int:
        """Dauer EINES Haupt-Pulses. Die Gesamtmenge bleibt `haupt_s`."""
        return pre_soak_puls_s(self.haupt_s, self.haupt_pulse)

    def haupt_puls_start_s(self, index: int) -> int:
        """Offset ab `gestartet_am`, an dem Puls `index` (1-basiert) faellt."""
        return self.pause_s + (index - 1) * (self.haupt_puls_s + self.haupt_pause_s)

    @property
    def ende_s(self) -> int:
        """Offset, ab dem die gesamte Sequenz vorbei ist.

        T-0447: Formel in `kanal_zustand`, weil der Kanal-Zustands-Check sie
        auf DB-Zeilen anwenden muss (dort gibt es kein `PreSoakLauf`-Objekt).
        Zwei Kopien der Formel waeren genau die Doppel-Wahrheit, die T-0447
        aufloest.
        """
        return pre_soak_ende_s(
            self.pause_s, self.haupt_s, self.haupt_pulse, self.haupt_pause_s,
        )

    def faelliger_puls(self, verstrichen: float) -> int:
        """Hoechster Puls-Index (1-basiert), dessen Startzeit erreicht ist.

        0 = noch keiner faellig. Wird gegen `haupt_pulse_gestartet` geprueft;
        ist er groesser, steht ein Start aus.
        """
        faellig = 0
        for i in range(1, self.haupt_pulse + 1):
            if verstrichen >= self.haupt_puls_start_s(i):
                faellig = i
            else:
                break
        return faellig

    def status_dict(self) -> dict:
        return {
            "zone_id": self.zone_id,
            "kanal": self.kanal,
            "phase": self.phase,
            "pre_soak_s": self.pre_soak_s,
            "pause_s": self.pause_s,
            "haupt_s": self.haupt_s,
            # T-0437: die UI muss "Puls 2 von 3" zeigen koennen, sonst liest
            # sich eine Soak-Pause wie ein haengender Lauf.
            "haupt_pulse": self.haupt_pulse,
            "haupt_pause_s": self.haupt_pause_s,
            "haupt_pulse_gestartet": self.haupt_pulse_gestartet,
            # T-0466: MIT Zonenangabe. `gestartet_am` ist Berlin-naiv (DB-
            # Konvention); ohne Offset interpretiert der Browser den String als
            # seine EIGENE Lokalzeit. In Berlin stimmt das zufaellig, auf einem
            # Handy in einer anderen Zeitzone driftet der Pre-Soak-Countdown --
            # und zwar unauffaellig, weil der Countdown des Live-Laufs daneben
            # korrekt laeuft (`ventil_sicherung.py`, `gestartet`, schon lange
            # mit `.astimezone()`). Klasse: `fehlerpattern_naive_utc_in_db`.
            "gestartet_am": self.gestartet_am.astimezone().isoformat(),
            "fehler": self.fehler,
            # T-0431: der Ausloeser gehoert in den Status. Die Karte
            # beschriftete jeden laufenden Pre-Soak als "Manuell aktiv",
            # weil sie ihn nicht kannte -- auch einen, den die Automatik
            # gestartet hat. Der Wert steht in der DB (`pre_soak_state.
            # ausloser`), kam aber nie im Frontend an.
            "ausloser": self.ausloser.value,
        }


class PreSoakManager:
    """Verwaltet Pre-Soak-Sequenzen pro Zone als loop-getriebene State-Machine."""

    def __init__(
        self,
        ventil_sicherung: VentilSicherung,
        speicher: Speicher | None = None,
        erlaubte_zone_ids: set[str] | None = None,
        puls_gate: Callable[
            [int, list[str]], Awaitable[tuple[bool, str | None]]
        ] | None = None,
        haupt_start_callback: Callable[
            ["PreSoakLauf"], Awaitable[None]
        ] | None = None,
        automatik_scharf: Callable[[str], bool] | None = None,
    ):
        self._sicherung = ventil_sicherung
        self._speicher = speicher
        # T-0437: wird VOR jedem Folge-Puls (Index >= 2) gefragt: "darf dieser
        # Kanal noch giessen?". None = kein Gate (Bestandsverhalten, und bei
        # haupt_pulse=1 ohnehin nie erreicht). main.py verdrahtet es auf den
        # sensorbasierten Kanal-Max-Stop, der waehrend einer Soak-Pause sonst
        # nicht laeuft (dort ist das Ventil zu).
        self._puls_gate = puls_gate
        # T-0549: wird GENAU EINMAL je Sequenz gerufen, wenn der ERSTE
        # Haupt-Puls tatsaechlich geoeffnet hat. Nicht beim Start der Sequenz:
        # ein Pre-Soak, dem die Hauptdose nie folgt, ist kein gelaufener
        # Vorgang. Realfall T-0535: zwei von 24 Testlaeufen endeten nach dem
        # Pre-Soak (einmal belegte waldblumenhain den Hahn 2,5 h, einmal kam
        # die Hauptdose gar nicht), und beide hatten ihren Zaehler-Slot
        # trotzdem verbraucht -- Blockbalance 7/7/8 statt 8/8/8.
        # Fehler im Callback duerfen die Bewaesserung nicht anhalten.
        self._haupt_start_callback = haupt_start_callback
        # T-0594: "ist die Automatik fuer diese Referenzzone noch scharf?"
        # (ventilsteuerung_aktiv UND ist_auto_loop_zone, dieselbe Wahrheit wie
        # der Auto-Loop). Wird fuer AUTOMATIK-Laeufe vor JEDEM Schritt gefragt,
        # der ein Ventil oeffnen kann -- auch in `recover_aus_db`, das ueber
        # `_tick_lauf` geht. None = kein Gate (Bestandsverhalten fuer Aufrufer
        # ohne Konfig). Manuelle Laeufe fragt es nie.
        self._automatik_scharf = automatik_scharf
        # Multi-DSWC: ein Manager bedient nur die Zonen seiner Sicherung.
        self._erlaubte_zone_ids = set(erlaubte_zone_ids) if erlaubte_zone_ids else None
        # Pro Zone hoechstens eine Sequenz.
        self._laeufe: dict[str, PreSoakLauf] = {}
        # Serialisiert starte()/stoppe()/tick() -> race-freier Idempotenz-Check
        # (Loop-Task und API-Handler koennen parallel ticken).
        self._lock = asyncio.Lock()

    def laufender_lauf(self, zone_id: str) -> PreSoakLauf | None:
        """Gibt den aktuellen Lauf einer Zone zurueck (oder None).

        ACHTUNG (T-0411): rein zone-gekeyt. Fuer die Frage "laeuft an DIESER
        Zone gerade Wasser?" ist das die falsche Frage, wenn mehrere Zonen am
        selben Ventil-Kanal haengen -- dann nutze `lauf_fuer_kanal_der_zone`.
        """
        return self._laeufe.get(zone_id)

    def lauf_fuer_kanal_der_zone(self, zone_id: str) -> PreSoakLauf | None:
        """T-0411: Lauf, der diese Zone PHYSISCH betrifft.

        Das Ventil haengt am Kanal, nicht an der Zone: bambuswald und
        bambuswald_yogaraum teilen sich (DSWC 1, Kanal 2). Ein Pre-Soak, den
        `bambuswald` gestartet hat, giesst den Yogaraum mit -- `_laeufe` ist
        aber `zone_id`-gekeyt, also fand die Yogaraum-Abfrage nichts und die
        UI meldete "ruhig", waehrend Wasser lief (User-Befund 19.07.).

        Reihenfolge: eigener AKTIVER Lauf, dann der aktive Lauf einer
        Geschwister-Zone (`zone_ids_kanal` traegt die Kanal-Zugehoerigkeit
        bereits, inkl. DSWC-Trennung -- s. `pre-soak-start`), erst dann der
        eigene BEENDETE Lauf. Beendete Fremd-Laeufe werden NICHT geliefert:
        der eigene Endzustand ist fuer die Karte relevant, der abgeschlossene
        Lauf der Nachbarzone nicht.

        T-0613 (Gate W3, B1): frueher gewann der eigene Lauf auch, wenn er
        schon beendet war. Dann verdeckte ein alter `fehler`/`fertig`-Lauf
        die laufende Sequenz der Nachbarzone am selben Kanal: manuell-stop
        ueber diese Zone beendete sie nicht (Hauptdose oeffnete), der
        Doppelstart-Guard in `starte` liess eine zweite Sequenz zu, und die
        Karte zeigte den alten Endzustand, waehrend Wasser lief.
        """
        eigen = self._laeufe.get(zone_id)
        if eigen is not None and eigen.phase not in _END_PHASEN:
            return eigen
        for lauf in self._laeufe.values():
            if lauf.phase in _END_PHASEN:
                continue
            if zone_id in lauf.zone_ids_kanal:
                return lauf
        return eigen

    def aktiver_lauf_fuer_kanal_der_zone(self, zone_id: str) -> PreSoakLauf | None:
        """T-0411: wie `lauf_fuer_kanal_der_zone`, aber NUR laufende Sequenzen.

        Fuer Guards gedacht ("darf ich den Kanal jetzt anfassen?"): dort
        interessiert ein bereits beendeter eigener Lauf nicht, wohl aber ein
        laufender der Nachbarzone. Wichtig, weil die Pause-Phase das Ventil
        SCHLIESST -- `VentilSicherung.starte()` sieht den Kanal dann frei und
        wuerde einen manuellen Start mitten in die Sequenz lassen.
        """
        lauf = self.lauf_fuer_kanal_der_zone(zone_id)
        if lauf is None or lauf.phase in _END_PHASEN:
            return None
        return lauf

    def verdraengung_fuer(self, lauf: PreSoakLauf) -> dict | None:
        """T-0618: hat der Hahn-Arbiter diese laufende Sequenz verdraengt?

        Quelle ist die Entscheidung des Arbiters (`HahnArbiter.verdraengung`
        ueber `VentilSicherung.hahn_verdraengung`), nicht eine Ableitung aus
        Phase und Nachbarlauf. Nur fuer laufende Sequenzen und nur, wenn die
        Verdraengung NACH dem Start dieser Sequenz fiel -- eine alte
        Verdraengung des Kanals gehoert zu einer frueheren Sequenz.
        Rueckgabe `{"seit": ISO mit Offset, "durch": [zone_ids]}` oder None.
        """
        if lauf.phase in _END_PHASEN:
            return None
        hole = getattr(self._sicherung, "hahn_verdraengung", None)
        if hole is None:
            return None
        try:
            verdraengung = hole(lauf.zone_id)
            seit = getattr(verdraengung, "seit", None)
            # Attrappen-Sicherungen (Tests) liefern hier beliebige Objekte:
            # nur ein echter Zeitpunkt zaehlt als Verdraengung.
            if not isinstance(seit, datetime) or seit < lauf.gestartet_am:
                return None
            durch = [str(z) for z in getattr(verdraengung, "durch", ())]
        except Exception:
            logger.exception("pre_soak.verdraengung_fehler", zone_id=lauf.zone_id)
            return None
        return {
            # Wie `gestartet_am` in `status_dict` mit Offset (T-0466).
            "seit": seit.astimezone().isoformat(),
            "durch": durch,
        }

    def alle_laufenden(self) -> list[PreSoakLauf]:
        return [l for l in self._laeufe.values() if l.phase not in _END_PHASEN]

    def notfall_betroffene_kanaele(self) -> list[tuple[str, int]]:
        """T-0612 (Gate G3-2): (Geraet, Kanal) aller laufenden Sequenzen.

        Rein lesend, ohne Lock (kein await). Die Notfall-Route fragt das VOR
        `notfall_abbrechen`: bisher leitete sie die Pre-Soak-Kanaele nur aus
        dessen Rueckgabe ab. Warf der Abbruch, blieb ein Kanal in der
        Pause-Phase (Ventil zu, also auch nicht in
        `VentilSicherung.notfall_betroffene_kanaele`) ohne Sperre, und der
        Tick oeffnete nach der Pause die Hauptdose.
        """
        geraet = self._sicherung.geraet_id
        kanaele: list[tuple[str, int]] = []
        for lauf in self.alle_laufenden():
            paar = (geraet, int(lauf.kanal))
            if paar not in kanaele:
                kanaele.append(paar)
        return kanaele

    def ist_aktiv(self, zone_id: str) -> bool:
        """True, wenn fuer die Zone eine Sequenz laeuft (inkl. Pause-Phase).

        T-0336: Der Auto-Loop nutzt das fuer Re-Entrancy -- in der Pause ist das
        Ventil zu (`VentilSicherung.ist_aktiv` False), die Sequenz laeuft aber.
        """
        lauf = self._laeufe.get(zone_id)
        return lauf is not None and lauf.phase not in _END_PHASEN

    def sekunden_bis_naechster_uebergang(
        self, jetzt: datetime | None = None
    ) -> float | None:
        """T-0346: Sekunden bis zur naechsten faelligen, ZEIT-getriebenen
        Phasen-Transition ueber alle aktiven Laeufe.

        Damit kann der feine Pre-Soak-Ticker exakt an der Wall-Clock-Grenze
        aufwachen und Phasenwechsel + Hauptdose auf die Sekunde feuern, statt
        bis zu einen Loop-Tick (~5 min) spaet. None, wenn kein Lauf eine
        zukuenftige zeit-getriebene Grenze hat (keine Laeufe oder nur End-
        phasen inkl. stop_fehler) -> der Ticker faellt auf sein Idle-Intervall
        zurueck, das den stop_fehler-Recheck (T-0342) mitnimmt.
        """
        jetzt = jetzt or datetime.now()
        bester: float | None = None
        for lauf in self._laeufe.values():
            if lauf.phase in _END_PHASEN:
                continue
            verstrichen = verstrichen_s(lauf.gestartet_am, jetzt)   # T-0593
            # T-0437: faellig, aber noch nicht gestartet -> sofort ticken.
            # Frueher haing das an `phase == "pause"`; mit Mehrfach-Puls steht
            # zwischen zwei Pulsen "haupt_pause", also am Zaehler pruefen.
            if lauf.faelliger_puls(verstrichen) > lauf.haupt_pulse_gestartet:
                if lauf.letzter_haupt_fehler_am is None:
                    delta = 0.5
                else:
                    delta = (
                        _HAUPT_RETRY_INTERVAL_S
                        - verstrichen_s(lauf.letzter_haupt_fehler_am, jetzt)
                    )
                if delta <= 0:
                    delta = 0.5
                bester = delta if bester is None else min(bester, delta)
                continue
            # Grenzen aufsteigend: pre_soak_s (->pause), jeder Puls-Start
            # (->haupt), jedes Puls-Ende (->haupt_pause) und ende_s (->fertig).
            # Ohne die Puls-Grenzen wacht der feine Ticker nur zum ersten Puls
            # auf und verschlaeft alle weiteren.
            grenzen = [lauf.pre_soak_s, lauf.ende_s]
            for i in range(1, lauf.haupt_pulse + 1):
                start_i = lauf.haupt_puls_start_s(i)
                grenzen.append(start_i)
                grenzen.append(start_i + lauf.haupt_puls_s)
            for grenze in sorted(set(grenzen)):
                delta = grenze - verstrichen
                if delta > 0:
                    bester = delta if bester is None else min(bester, delta)
                    break
        return bester

    async def _persistiere(self, lauf: PreSoakLauf) -> None:
        if self._speicher is None:
            return
        try:
            await self._speicher.setze_pre_soak_state(
                zone_id=lauf.zone_id,
                kanal=lauf.kanal,
                zone_ids_kanal=lauf.zone_ids_kanal,
                pre_soak_s=lauf.pre_soak_s,
                pause_s=lauf.pause_s,
                haupt_s=lauf.haupt_s,
                gestartet_am=lauf.gestartet_am,
                phase=lauf.phase,
                ausloser=lauf.ausloser.value,
                haupt_pulse=lauf.haupt_pulse,
                haupt_pause_s=lauf.haupt_pause_s,
                haupt_pulse_gestartet=lauf.haupt_pulse_gestartet,
                lauf_gruppe=lauf.lauf_gruppe or None,
            )
        except Exception:
            logger.exception("pre_soak.persist_fehler", zone_id=lauf.zone_id)

    async def _entferne_persistenz(self, zone_id: str) -> None:
        if self._speicher is None:
            return
        try:
            await self._speicher.loesche_pre_soak_state(zone_id)
        except Exception:
            logger.exception("pre_soak.persist_loesch_fehler", zone_id=zone_id)

    async def _fehler(self, lauf: PreSoakLauf, grund: str) -> None:
        lauf.phase = "fehler"
        lauf.fehler = grund
        await self._entferne_persistenz(lauf.zone_id)
        logger.error("pre_soak.fehler", zone_id=lauf.zone_id, grund=grund)

    async def starte(
        self,
        zone_id: str,
        kanal: int,
        zone_ids_kanal: list[str],
        pre_soak_min: int,
        pause_min: int,
        haupt_min: int,
        ausloser: Ausloser = Ausloser.MANUELL,
        haupt_pulse: int = 1,
        haupt_puls_pause_min: int = 0,
    ) -> tuple[bool, str | None]:
        """Startet eine Pre-Soak-Sequenz (legt State an + tickt den Puls sofort).

        `ausloser`: MANUELL (Dashboard, Default) oder AUTOMATIK (Auto-Loop,
        T-0343) -- wird in alle Ventil-Events des Laufs geschrieben.

        `pause_min` = Gesamt-Pause vom Pre-Soak-START bis Haupt-START. Die
        effektive Wartezeit ZWISCHEN Pre-Soak-Ende und Haupt-Start ist
        `pause_min - pre_soak_min`. Returns: (ok, fehlermeldung).
        """
        async with self._lock:
            # T-0411: kanal-weit pruefen, nicht nur zone-weit. Zwei Zonen am
            # selben Ventil-Kanal (bambuswald / bambuswald_yogaraum) teilen
            # sich die Hardware -- ein zweiter Pre-Soak auf der Geschwister-
            # Zone wuerde sonst durchkommen und dieselbe Sequenz doppelt
            # fahren. Der Belegt-Guard der VentilSicherung faengt das nicht:
            # in der Pause-Phase ist das Ventil zu.
            alter = self.aktiver_lauf_fuer_kanal_der_zone(zone_id)
            if alter is not None:
                woher = (
                    "" if alter.zone_id == zone_id
                    else f" auf Zone {alter.zone_id} am selben Kanal"
                )
                return False, f"Sequenz laeuft bereits{woher} (Phase {alter.phase})"
            if pre_soak_min <= 0 or pause_min <= 0 or haupt_min <= 0:
                return False, "Alle Dauern muessen > 0 sein"
            # T-0437: Aufteilung muss aufgehen. Ein Puls unter einer Minute ist
            # unter der Sensor-/Hardware-Aufloesung und waere nur Verschleiss.
            if haupt_pulse < 1:
                return False, "haupt_pulse muss >= 1 sein"
            if haupt_puls_pause_min < 0:
                return False, "haupt_puls_pause_min darf nicht negativ sein"
            if haupt_pulse > 1 and (haupt_min * 60) // haupt_pulse < 60:
                return False, (
                    f"Hauptdose {haupt_min} min auf {haupt_pulse} Pulse ergibt "
                    "unter 1 min pro Puls"
                )
            if pause_min < pre_soak_min:
                return False, (
                    f"pause_min ({pause_min}) muss >= pre_soak_min "
                    f"({pre_soak_min}) sein"
                )

            gestartet = datetime.now()
            lauf = PreSoakLauf(
                zone_id=zone_id, kanal=kanal,
                zone_ids_kanal=list(zone_ids_kanal),
                pre_soak_s=pre_soak_min * 60,
                pause_s=pause_min * 60,
                haupt_s=haupt_min * 60,
                haupt_pulse=haupt_pulse,
                haupt_pause_s=haupt_puls_pause_min * 60,
                gestartet_am=gestartet,
                lauf_gruppe=f"presoak_{zone_id}_{gestartet.strftime('%Y%m%d%H%M%S')}",
                ausloser=ausloser,
            )
            self._laeufe[zone_id] = lauf
            logger.info(
                "pre_soak.gestartet",
                zone_id=zone_id, kanal=kanal,
                pre_soak_min=pre_soak_min, pause_min=pause_min,
                haupt_min=haupt_min,
            )
            # Puls sofort starten (nicht erst beim naechsten Loop-Tick).
            await self._tick_lauf(lauf, gestartet)
            if lauf.phase == "fehler":
                return False, lauf.fehler
            return True, None

    async def stoppe(self, zone_id: str) -> tuple[bool, str | None]:
        """Bricht eine laufende Sequenz ab und stoppt ein evtl. offenes Ventil."""
        async with self._lock:
            lauf = self._laeufe.get(zone_id)
            if lauf is None or lauf.phase in _END_PHASEN:
                return False, "Keine laufende Sequenz fuer diese Zone"
            # Ventil nur stoppen, wenn es offen ist (pre_soak/haupt). In der
            # Pause ist nichts offen -> kein Stop noetig.
            if self._sicherung.ist_aktiv(lauf.kanal):
                try:
                    # T-0343: Close mit dem Lauf-Ausloser (konsistent mit den
                    # OEFFNEN-Events; ein Auto-Lauf bleibt durchgehend AUTOMATIK).
                    erfolg = await self._sicherung.stoppe(
                        lauf.kanal, lauf.ausloser,
                    )
                except Exception:
                    logger.exception("pre_soak.stop_fehler", zone_id=zone_id)
                    erfolg = False
                if not erfolg:
                    lauf.phase = "stop_fehler"
                    lauf.fehler = "Ventil-Stop fehlgeschlagen; Zustand unklar"
                    await self._persistiere(lauf)
                    logger.error("pre_soak.stop_fehlgeschlagen", zone_id=zone_id)
                    return False, lauf.fehler
            lauf.phase = "fehler"
            lauf.fehler = "Vom User abgebrochen"
            await self._entferne_persistenz(zone_id)
            logger.info("pre_soak.abgebrochen", zone_id=zone_id)
            return True, None

    async def notfall_abbrechen(self, grund: str = "notfall_stopp") -> list[str]:
        """T-0589: Beendet ALLE laufenden Sequenzen dieses Managers.

        Aufgerufen vom Notfall-Stopp (`/api/notfall-stopp`) VOR dem Schliessen
        der Ventile. Vorher schloss der Notfall-Stopp nur das gerade offene
        Ventil; der Lauf blieb in `pre_soak`/`pause` stehen und der naechste
        Tick oeffnete zur Sollzeit die Hauptdose (Gesamtreview HW-1/AT-1). In
        der Pause-Phase bewirkte der Knopf gar nichts, weil dort kein Ventil
        offen ist.

        Unter `self._lock`, damit kein paralleler `tick()` zwischen Abbruch
        und Ventil-Close die Hauptdose startet. Die Persistenz wird geloescht,
        damit `recover_aus_db` nach einem Neustart keinen der Laeufe wieder
        aufnimmt.

        Schliesst bewusst KEIN Ventil: das macht der Notfall-Stopp direkt
        danach ueber `VentilSicherung.notfall_stopp()`, fuer alle Kanaele
        gleich. `stop_fehler` zaehlt als Endphase und bleibt unberuehrt; der
        Tick oeffnet dort nie etwas.

        Returns: zone_ids der abgebrochenen Laeufe.
        """
        abgebrochen: list[str] = []
        async with self._lock:
            for lauf in list(self._laeufe.values()):
                if lauf.phase in _END_PHASEN:
                    continue
                phase_vorher = lauf.phase
                lauf.phase = "fehler"
                lauf.fehler = "Notfall-Stopp: Sequenz abgebrochen"
                await self._entferne_persistenz(lauf.zone_id)
                abgebrochen.append(lauf.zone_id)
                logger.warning(
                    "pre_soak.notfall_abgebrochen",
                    zone_id=lauf.zone_id, kanal=lauf.kanal,
                    phase_vorher=phase_vorher, grund=grund,
                    lauf_gruppe=lauf.lauf_gruppe or None,
                )
        return abgebrochen

    async def tick(self, jetzt: datetime | None = None) -> None:
        """Treibt alle laufenden Sequenzen einen Schritt weiter (idempotent).

        Vom Entscheidungsloop pro Zyklus aufgerufen. Macht pro Lauf hoechstens
        einen faelligen Phasen-Uebergang (Wall-Clock-getrieben).
        """
        jetzt = jetzt or datetime.now()
        # T-0610 E14: Frost-Vorhersage VOR dem Lock laden. Sonst haelt ein
        # haengender Open-Meteo-Abruf (Timeout 10 s je Standort) den Lock,
        # und `notfall_abbrechen` wartet so lange. Die Frostsperre prueft
        # weiter in `bewaessere` unter dem Lock, vor dem Oeffnen -- nur trifft
        # sie dort jetzt den Cache. Bewusst nur hier und nicht in `starte`:
        # dort entsteht der Lauf erst unter dem Lock. Ein Vorladen davor
        # liesse einen Notfall-Stopp waehrenddessen durch, ohne dass sein
        # Abbruch den gleich danach angelegten Lauf erfasst. Der Start-
        # Entscheid hat den Cache ohnehin Sekunden vorher gefuellt.
        await self._frost_vorladen()
        async with self._lock:
            for lauf in list(self._laeufe.values()):
                await self._tick_lauf(lauf, jetzt)

    async def _frost_vorladen(self) -> None:
        """T-0610 E14: Vorhersage fuer laufende Automatik-Sequenzen laden
        (nur die koennen an der Frostsperre haengen)."""
        zone_ids = sorted({
            zid
            for lauf in list(self._laeufe.values())
            if lauf.ausloser == Ausloser.AUTOMATIK
            and lauf.phase not in _END_PHASEN
            for zid in lauf.zone_ids_kanal
        })
        if not zone_ids:
            return
        vorladen = getattr(self._sicherung, "frost_vorhersage_vorladen", None)
        if not callable(vorladen):
            return
        try:
            await vorladen(zone_ids)
        except Exception:
            logger.exception("pre_soak.frost_vorladen_fehler", zonen=zone_ids)

    async def _tick_lauf(self, lauf: PreSoakLauf, jetzt: datetime) -> None:
        """State-Machine fuer EINEN Lauf. Erwartet, dass `self._lock` gehalten
        wird. Macht nur den faelligen, noch nicht erfolgten Uebergang."""
        # T-0342: stop_fehler (User-Abbruch, Ventil-Stop fehlgeschlagen ->
        # Zustand unklar, Ventil evtl. noch offen) bleibt als Warnung sichtbar,
        # SOLANGE die Sicherung den Kanal noch aktiv meldet. Sobald Watchdog/
        # Cloud-Timer geschlossen haben (ist_aktiv False), ist der Zustand
        # geklaert -> auf benignes fehler aufloesen, damit die Per-Zone-Karte
        # die Warnung nicht ewig haelt -- ohne den echten offenen Zustand je zu
        # maskieren (offenes Ventil -> ist_aktiv True -> Warnung bleibt).
        if lauf.phase == "stop_fehler":
            if not self._sicherung.ist_aktiv(lauf.kanal):
                lauf.phase = "fehler"
                lauf.fehler = (
                    "Ventil-Stop war fehlgeschlagen; Ventil inzwischen geschlossen"
                )
                await self._entferne_persistenz(lauf.zone_id)
                logger.info("pre_soak.stop_fehler_aufgeloest", zone_id=lauf.zone_id)
            return
        if lauf.phase in _END_PHASEN:
            return
        # T-0594: Die dreistufige Scharfschaltung (T-0334) galt nur beim START
        # einer Auto-Sequenz. Konfig wird nur beim Dienststart geladen;
        # Abschalten heisst Config aendern plus Neustart -- und genau dann
        # nahm `recover_aus_db` die gespeicherte AUTOMATIK-Sequenz wieder auf,
        # und der Tick oeffnete nach der Pause die Hauptdose bzw. die
        # restlichen Pulse. Der sensorbasierte Loop-Max-Stop fiel dabei
        # ebenfalls aus (er steht hinter `if not auto_loop_aktiv`). Darum hier,
        # vor jedem Uebergang: nicht mehr scharf -> Sequenz sichtbar beenden.
        # Ein evtl. noch offener Puls wird NICHT aktiv geschlossen (die Cloud
        # schliesst ihn nach seiner Dauer); es oeffnet nur nichts mehr.
        if (
            lauf.ausloser == Ausloser.AUTOMATIK
            and self._automatik_scharf is not None
        ):
            try:
                scharf = bool(self._automatik_scharf(lauf.zone_id))
            except Exception:
                # Fail-closed: lieber eine Auto-Sequenz beenden als gegen
                # einen abgeschalteten Schalter weitergiessen.
                logger.exception(
                    "pre_soak.automatik_scharf_fehler", zone_id=lauf.zone_id,
                )
                scharf = False
            if not scharf:
                phase_vorher = lauf.phase
                await self._fehler(lauf, AUTOMATIK_ABGESCHALTET)
                logger.warning(
                    "pre_soak.automatik_abgeschaltet",
                    zone_id=lauf.zone_id, kanal=lauf.kanal,
                    phase_vorher=phase_vorher,
                    haupt_pulse_gestartet=lauf.haupt_pulse_gestartet,
                    ventil_noch_offen=self._sicherung.ist_aktiv(lauf.kanal),
                )
                return
        # T-0593: ueber UTC und nie negativ. Naiv gerechnet war ein Lauf, der
        # am 25.10. vor 03:00 Sommerzeit startet, nach der Umstellung bis zu
        # eine Stunde "in der Zukunft" gestartet: die Hauptdose kam rund eine
        # Stunde zu spaet auf eine verpuffte Vorbenetzung (T-0553). Im Maerz
        # springt dieselbe Rechnung eine Stunde vor und verwirft die Hauptdose
        # als "Fenster verpasst".
        verstrichen = verstrichen_s(lauf.gestartet_am, jetzt)
        rang = _PHASE_RANG.get(lauf.phase, 0)
        # T-0437 SICHERHEIT: die Idempotenz der Haupt-Pulse haengt jetzt am
        # Zaehler statt am Phasen-Rang. Ein State, der VOR der Migration
        # geschrieben wurde (oder von einem Aufrufer ohne die neuen Felder),
        # hat phase="haupt" aber Zaehler 0 -- der Tick wuerde Puls 1 dann ein
        # ZWEITES MAL giessen. Deshalb den Zaehler aus der Phase nachziehen,
        # bevor irgendetwas ausgewertet wird. Regression:
        # `test_recover_in_haupt_ruft_kein_neues_open` hat genau das gefangen.
        if lauf.haupt_pulse_gestartet == 0 and rang >= _PHASE_RANG["haupt"]:
            lauf.haupt_pulse_gestartet = 1

        # Hauptdose faellig (verstrichen >= pause_s) und noch nicht gelaufen:
        # starten -- AUCH wenn das nominale Fenster [pause_s, pause_s+haupt_s]
        # schon ueberschritten ist (T-0344). Dieser Zweig MUSS vor dem fertig-
        # Zweig stehen, sonst verschluckt fertig eine Hauptdose, deren Fenster
        # kuerzer als der Loop-Tick ist (haupt_s < 300s) oder die ein Laptop-
        # Sleep uebersprang. Nur innerhalb der Nachzug-Toleranz starten; danach
        # ist die Vorbenetzung verpufft -> sichtbar als fehler markieren statt
        # eine veraltete Dose blind zu feuern.
        # T-0437: pro Puls statt einmalig. `faelliger_puls` liefert den
        # hoechsten Index, dessen Startzeit erreicht ist; groesser als
        # `haupt_pulse_gestartet` heisst "steht aus".
        faellig = lauf.faelliger_puls(verstrichen)
        if faellig > lauf.haupt_pulse_gestartet:
            index = lauf.haupt_pulse_gestartet + 1
            start_s = lauf.haupt_puls_start_s(index)
            # T-0550: flaches Fenster, bewusst OHNE `haupt_puls_s` -- die
            # erlaubte Verspaetung ist eine Eigenschaft des Bodens und des
            # Loops, keine der geplanten Dosis.
            # T-0553: und knapp genug, dass die Hauptdose keinen toten
            # Pre-Soak mehr nutzt (siehe Konstante).
            grenze = start_s + max(_LOOP_TICK_S, _HAUPT_NACHZUG_FENSTER_S)
            if verstrichen <= grenze:
                if (
                    lauf.letzter_haupt_fehler_am is not None
                    and verstrichen_s(lauf.letzter_haupt_fehler_am, jetzt)
                    < _HAUPT_RETRY_INTERVAL_S
                ):
                    return
                # T-0437: Sicherheits-Gate VOR jedem Folge-Puls. Waehrend einer
                # Soak-Pause ist das Ventil zu; der Kanal-Max-Stop im
                # Entscheidungsloop prueft dort NICHT (main.py: er verlangt
                # `ist_aktiv(kanal)` und loggt sonst `pre_soak_pause_skip`).
                # Bei einem Puls gab es ein blindes Fenster, bei drei sind es
                # zwei -- der Folge-Puls wuerde ungeprueft feuern, obwohl der
                # Sensor waehrend des Einsickerns ueber die Max-Schwelle
                # gestiegen sein kann. Der erste Puls braucht das nicht: dort
                # hat der Loop soeben entschieden.
                if index > 1 and self._puls_gate is not None:
                    try:
                        weiter, gate_grund = await self._puls_gate(
                            lauf.kanal, lauf.zone_ids_kanal,
                        )
                    except Exception:
                        # Gate-Fehler darf nicht giessen: konservativ abbrechen.
                        logger.exception(
                            "pre_soak.puls_gate_fehler", zone_id=lauf.zone_id,
                        )
                        weiter, gate_grund = False, "Puls-Gate nicht auswertbar"
                    if not weiter:
                        lauf.phase = "fertig"
                        lauf.fehler = None
                        await self._entferne_persistenz(lauf.zone_id)
                        logger.info(
                            "pre_soak.puls_gate_stopp",
                            zone_id=lauf.zone_id, kanal=lauf.kanal,
                            puls=index, von=lauf.haupt_pulse, grund=gate_grund,
                        )
                        return
                if rang < _PHASE_RANG["pause"]:
                    lauf.phase = "pause"
                erfolg = await self._sicherung.bewaessere(
                    lauf.kanal, lauf.zone_ids_kanal, lauf.haupt_puls_s,
                    lauf.ausloser,
                    lauf_gruppe=lauf.lauf_gruppe or None, phase="haupt",
                )
                if erfolg:
                    # T-0549: erster Haupt-Puls dieser Sequenz? Dann ist ab
                    # hier die Hauptdose tatsaechlich gelaufen. `index >= 2`
                    # meldet nicht erneut, und ein aus der Persistenz
                    # wiederhergestellter Lauf traegt oben schon
                    # `haupt_pulse_gestartet = 1` -- er meldet also auch nach
                    # einem Neustart nicht doppelt.
                    erster_haupt_puls = lauf.haupt_pulse_gestartet == 0
                    lauf.phase = "haupt"
                    lauf.haupt_pulse_gestartet = index
                    lauf.fehler = None
                    lauf.letzter_haupt_fehler_am = None
                    await self._persistiere(lauf)
                    if lauf.haupt_pulse > 1:
                        logger.info(
                            "pre_soak.haupt_puls_gestartet",
                            zone_id=lauf.zone_id, puls=index,
                            von=lauf.haupt_pulse, dauer_s=lauf.haupt_puls_s,
                        )
                    if erster_haupt_puls and self._haupt_start_callback:
                        try:
                            await self._haupt_start_callback(lauf)
                        except Exception:
                            logger.exception(
                                "pre_soak.haupt_start_callback_fehler",
                                zone_id=lauf.zone_id,
                                lauf_gruppe=lauf.lauf_gruppe or None,
                            )
                else:
                    lauf.letzter_haupt_fehler_am = jetzt
                    lauf.fehler = "Hauptdose konnte nicht starten; Retry geplant"
                    await self._persistiere(lauf)
                    logger.warning(
                        "pre_soak.haupt_retry_geplant",
                        zone_id=lauf.zone_id,
                        kanal=lauf.kanal,
                        puls=index,
                        retry_in_s=_HAUPT_RETRY_INTERVAL_S,
                    )
            else:
                # T-0618 (LI-9, nur Text; Phase und Log-Level bleiben): wurde
                # die Sequenz am Hahn verdraengt, ist das die Ursache, nicht
                # ein verschluckter Tick.
                verdraengt = self.verdraengung_fuer(lauf)
                if verdraengt is not None:
                    durch = ", ".join(verdraengt["durch"]) or "andere Zone"
                    grund = (
                        f"{HAUPTDOSE_VERDRAENGT} (Puls {index}/{lauf.haupt_pulse}, "
                        f"Hahn belegt durch {durch}), setzt neu an"
                    )
                else:
                    grund = (
                        f"Hauptdose-Fenster verpasst (Puls {index}/"
                        f"{lauf.haupt_pulse}, Tick/Sleep > Toleranz)"
                    )
                await self._fehler(lauf, grund)
            return

        # Sequenz komplett vorbei und alle Pulse liefen -> fertig.
        if verstrichen >= lauf.ende_s:
            lauf.phase = "fertig"
            await self._entferne_persistenz(lauf.zone_id)
            logger.info("pre_soak.fertig", zone_id=lauf.zone_id)
            return

        # T-0437: zwischen zwei Pulsen (Ventil zu) sichtbar als Soak-Pause.
        # Ohne das stuende die Karte auf "haupt", waehrend nichts laeuft.
        if (
            lauf.haupt_pulse_gestartet >= 1
            and lauf.haupt_pulse_gestartet < lauf.haupt_pulse
            and verstrichen >= (
                lauf.haupt_puls_start_s(lauf.haupt_pulse_gestartet)
                + lauf.haupt_puls_s
            )
        ):
            if lauf.phase != "haupt_pause":
                lauf.phase = "haupt_pause"
                await self._persistiere(lauf)
            return

        # Pause-Phase (Ventil zu): nur Phase markieren.
        if verstrichen >= lauf.pre_soak_s:
            if rang < _PHASE_RANG["pause"]:
                lauf.phase = "pause"
                await self._persistiere(lauf)
            return

        # Puls-Fenster: Puls starten, falls noch nicht.
        if rang < _PHASE_RANG["pre_soak"]:
            lauf.phase = "pre_soak"
            await self._persistiere(lauf)
            erfolg = await self._sicherung.bewaessere(
                lauf.kanal, lauf.zone_ids_kanal, lauf.pre_soak_s,
                lauf.ausloser,
                lauf_gruppe=lauf.lauf_gruppe or None, phase="pre_soak",
            )
            if not erfolg:
                await self._fehler(lauf, "Pre-Soak konnte nicht starten")

    async def recover_aus_db(self, *, sofort_ticken: bool = True) -> int:
        """T-0116/T-0336: Laedt persistierte Sequenzen nach Restart zurueck in
        den Speicher und tickt sie (faellige Uebergaenge nachziehen).

        T-0649 (Gate N1): `sofort_ticken=False` laedt nur. Faellige Uebergaenge
        zieht dann der regulaere Ticker nach -- fuer den Start, bei dem der
        Ventilabgleich mit der Cloud gescheitert ist.

        Returns: Anzahl wiederhergestellter (nicht abgelaufener) Sequenzen.
        """
        if self._speicher is None:
            return 0
        async with self._lock:
            states = await self._speicher.hole_pre_soak_states()
            jetzt = datetime.now()
            geladen: list[PreSoakLauf] = []
            for s in states:
                zone_id = s["zone_id"]
                if (self._erlaubte_zone_ids is not None
                        and zone_id not in self._erlaubte_zone_ids):
                    continue
                if zone_id in self._laeufe:
                    continue
                seit_start_s = verstrichen_s(s["gestartet_am"], jetzt)
                # T-0344: KEINE eigene "abgelaufen"-Entscheidung mehr hier.
                # Frueher wurde ein State mit verstrichen >= pause_s+haupt_s
                # verworfen -- isomorph zum verschluckten Hauptdose-Bug (eine nie
                # gelaufene Hauptdose ging still verloren statt nachgezogen zu
                # werden) UND eine zweite Wahrheit ueber "fertig/verfehlt". Alle
                # erlaubten States laden; _tick_lauf unten ist die EINZIGE
                # Instanz, die nachzieht / fertig / verfehlt entscheidet.
                lauf = PreSoakLauf(
                    zone_id=zone_id, kanal=s["kanal"],
                    zone_ids_kanal=list(s["zone_ids_kanal"]),
                    pre_soak_s=s["pre_soak_s"],
                    pause_s=s["pause_s"],
                    haupt_s=s["haupt_s"],
                    gestartet_am=s["gestartet_am"],
                    phase=s["phase"],
                    # T-0343: Ausloser aus dem persistierten State -> ein Auto-
                    # Pre-Soak wird nach Restart als AUTOMATIK fortgesetzt.
                    ausloser=Ausloser(s.get("ausloser", "manuell")),
                    # T-0437: Puls-Zaehler mitnehmen. Ohne ihn faengt ein
                    # Restart mitten in der Sequenz wieder bei Puls 1 an und
                    # giesst bereits gelaufene Pulse erneut.
                    haupt_pulse=s.get("haupt_pulse", 1) or 1,
                    haupt_pause_s=s.get("haupt_pause_s", 0) or 0,
                    haupt_pulse_gestartet=s.get("haupt_pulse_gestartet", 0) or 0,
                    # T-0667: dieselbe Sequenz wie vor dem Neustart. Zeilen aus
                    # der Zeit vor der Spalte bleiben ungruppiert.
                    lauf_gruppe=s.get("lauf_gruppe") or "",
                )
                self._laeufe[zone_id] = lauf
                geladen.append(lauf)
                logger.info(
                    "pre_soak.recover",
                    zone_id=zone_id, phase=s["phase"],
                    verstrichen_s=int(seit_start_s),
                )
            # Faellige Uebergaenge sofort nachziehen (z.B. Hauptdose aus Pause --
            # auch wenn das Fenster knapp ueberschritten ist, T-0344).
            for lauf in geladen if sofort_ticken else ():
                await self._tick_lauf(lauf, jetzt)
            # Beim Recovery sofort beendete Laeufe (fertig / verfehlt) nicht im
            # Speicher halten: der DB-State ist dann schon weg, der In-Memory-
            # Lauf waere ein Zombie in laufender_lauf. "Wiederhergestellt" =
            # danach noch aktiv (Pause/Haupt laeuft weiter).
            # T-0594: Ausnahme -- eine Sequenz, die die abgeschaltete
            # Automatik beendet hat, bleibt sichtbar (Status-Route zeigt den
            # Grund), sonst endete sie nach einem Neustart spurlos.
            for lauf in geladen:
                if (lauf.phase in _END_PHASEN
                        and lauf.fehler != AUTOMATIK_ABGESCHALTET):
                    self._laeufe.pop(lauf.zone_id, None)
            return sum(1 for lauf in geladen if lauf.phase not in _END_PHASEN)
