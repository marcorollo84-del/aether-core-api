"""Aether-Core API 2.2.0 (missioni del giorno, titoli e cornici).

Destinazione: Render.

Variabili d'ambiente:
  AETHER_SESSION_SECRET   obbligatoria, almeno 32 caratteri casuali. Senza, l'API non parte.
  AETHER_CARDS_REGISTRY   percorso del registro carte (predefinito: cards_registry.json).
                          Se il file manca o contiene errori, l'API non parte.
  AETHER_DB_PATH          percorso del database SQLite (predefinito: aether_core.db).
  AETHER_MAX_DAILY_TRAINS allenamenti al giorno (predefinito: 3).
  AETHER_TRAIN_XP         XP per ogni allenamento (predefinito: 40).
  AETHER_ENV              "dev" solo sul proprio PC: accetta le pagine aperte in locale.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.algorithms import AES
from cryptography.hazmat.primitives.cmac import CMAC
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

API_VERSION = "2.2.0"
DB_PATH = os.getenv("AETHER_DB_PATH", "aether_core.db")
REGISTRY_PATH = Path(os.getenv("AETHER_CARDS_REGISTRY", "cards_registry.json"))
MAX_DAILY_TRAINS = int(os.getenv("AETHER_MAX_DAILY_TRAINS", "3"))
TRAIN_XP = int(os.getenv("AETHER_TRAIN_XP", "40"))
IS_DEV = os.getenv("AETHER_ENV", "").strip().lower() == "dev"

SESSION_SECONDS = 30 * 60      # durata della sessione dopo uno scan valido
SCAN_REPEAT_SECONDS = 60       # stesso scan inviato due volte: accettato solo entro questo tempo
TRAIN_REPEAT_SECONDS = 20      # un minigioco dura 30 secondi: un secondo invio più rapido è un doppione
MIN_SECRET_LENGTH = 32
MAX_BODY_BYTES = 16 * 1024     # nessuna richiesta del gioco si avvicina a questa misura
CARD_ID_PATTERN = r"[A-Z0-9-]{10,40}"

# Regole della cura: numeri iniziali, da tarare con i primi giocatori.
STATS = ("forza", "velocita", "strategia")
MAX_STAT = 20
MAX_ENERGY = 100
START_ENERGY = 70
ENERGY_POINT_SECONDS = 20 * 60  # un punto ogni 20 minuti = 3 punti l'ora
CHARGED_FROM = 60               # da questa energia in su l'eroe è Carico
HUNGRY_BELOW = 25               # sotto questa energia è Affamato
MAINTENANCE_ENERGY = 20

# La cura non dà XP né statistiche: serve a tenere alti energia e umore.
# I quattro cibi valgono uguale in ogni fazione, cambiano solo nome e icona: nessuna è avvantaggiata.
FOOD_ENERGY = {"comune": 15, "buono": 25, "raro": 40, "speciale": 70}
FACTION_FOODS = {
    "VOLT-TECH": {
        "comune": ("Pila Croccante", "🔋"), "buono": ("Succo di Fulmine", "🧃"),
        "raro": ("Nucleo di Plasma", "🔮"), "speciale": ("Tempesta in Barattolo", "🌩️"),
    },
    "MAGMA-CORE": {
        "comune": ("Carboncino Croccante", "🍘"), "buono": ("Zuppa di Lava", "🍲"),
        "raro": ("Cristallo di Magma", "🔶"), "speciale": ("Cuore di Vulcano", "🌋"),
    },
    "BIO-WILD": {
        "comune": ("Bacca Luminosa", "🫐"), "buono": ("Nettare di Fiore", "🌺"),
        "raro": ("Linfa Pura", "🍯"), "speciale": ("Frutto Antico", "🥭"),
    },
    "CYBER-FROST": {
        "comune": ("Cubetto di Brina", "🧊"), "buono": ("Granita Polare", "🍧"),
        "raro": ("Frammento Criogenico", "💎"), "speciale": ("Stella di Ghiaccio", "🌟"),
    },
}
MAX_FOOD = 20                   # scorta massima per ogni cibo
GIFT_COMMON = 2                 # cibi comuni in ogni dono giornaliero
# Il cibo in più cresce con i giorni di fila; dopo il settimo si ricomincia. Niente premi a caso.
GIFT_BONUS = ("buono", "buono", "raro", "buono", "buono", "raro", "speciale")

# Missioni del giorno. I premi sono solo estetici: titoli e cornici non cambiano danni, XP o cibo.
MISSIONS = (
    {"id": "sfida", "icon": "⚔️", "name": "Combatti una sfida", "hint": "Con un amico o con un avversario casuale"},
    {"id": "speciale", "icon": "🌟", "name": "Usa la mossa speciale", "hint": "In una sfida vera, vinta o persa"},
    {"id": "cura", "icon": "💚", "name": "Accudisci il campione", "hint": "Dagli un cibo o fai la manutenzione"},
)
# Medaglie: ognuna sblocca un titolo. "count" dice quale conteggio di tally() va guardato.
BADGES = (
    {"id": "sfidante", "icon": "🥇", "title": "Sfidante", "how": "Vinci la prima sfida", "count": "wins", "goal": 1},
    {"id": "in-missione", "icon": "🎯", "title": "In Missione", "how": "Completa le 3 missioni di un giorno", "count": "days", "goal": 1},
    {"id": "gladiatore", "icon": "🛡️", "title": "Gladiatore", "how": "Vinci 10 sfide", "count": "wins", "goal": 10},
    {"id": "leggenda", "icon": "👑", "title": "Leggenda dell'Arena", "how": "Vinci 30 sfide", "count": "wins", "goal": 30},
    {"id": "conquistatore", "icon": "🏰", "title": "Conquistatore", "how": "Batti un campione di ogni fazione", "count": "factions", "goal": 4},
    {"id": "giramondo", "icon": "🌍", "title": "Giramondo", "how": "Combatti 5 sfide casuali", "count": "random", "goal": 5},
    {"id": "spettacolo", "icon": "🎆", "title": "Re dello Spettacolo", "how": "Usa la speciale in 5 giorni diversi", "count": "speciale", "goal": 5},
    {"id": "cuore", "icon": "💖", "title": "Cuore Grande", "how": "Accudisci il campione in 7 giorni diversi", "count": "cura", "goal": 7},
    {"id": "fedele", "icon": "🎁", "title": "Amico Fedele", "how": "Ritira il dono per 7 giorni di fila", "count": "streak", "goal": 7},
    {"id": "veterano", "icon": "🎖️", "title": "Veterano", "how": "Arriva al livello 6", "count": "level", "goal": 6},
)
# Cornici: giorni con tutte e 3 le missioni completate, anche non di fila. Dalla più semplice alla più rara.
FRAMES = (
    {"id": "bronzo", "name": "Bronzo", "goal": 1},
    {"id": "argento", "name": "Argento", "goal": 3},
    {"id": "oro", "name": "Oro", "goal": 7},
    {"id": "aether", "name": "Aether", "goal": 15},
)

# Regole del duello: numeri iniziali, da tarare con i primi giocatori.
DUEL_HP = 90
DUEL_ROUNDS = 3
DUEL_MOVES = ("forza", "velocita", "strategia", "speciale")
BEATS = {"forza": "velocita", "velocita": "strategia", "strategia": "forza"}
EDGE_WIN, EDGE_LOSE = 1.3, 0.8                 # vantaggio e svantaggio tra le tre mosse
MOOD_FACTOR = {"Carico": 1.1, "In Attesa": 1.0, "Affamato": 0.9, "Affaticato": 0.9}
SPECIAL_BOOST = 1.15                            # speciale potenziata, con la soglia scritta sulla scheda
SPECIAL_NEEDS = {
    "sparky-bit": ("velocita", 16), "root": ("strategia", 16), "kilowatt": ("forza", 16),
    "krag-core": ("forza", 17), "blaze": ("velocita", 15), "vulkan": ("forza", 16),
    "hornet": ("velocita", 17), "roxy": ("strategia", 15), "barkus": ("forza", 16),
    "cryo-spectre": ("strategia", 17), "blizzard": ("forza", 15), "shiver": ("velocita", 16),
}
DUEL_WAIT_SECONDS = 15 * 60     # una sfida senza avversario scade
DUEL_MOVE_SECONDS = 75          # tempo per scegliere, animazioni del round prima comprese
DUEL_FIRST_MOVE_SECONDS = 120   # primo round con un amico: chi ha mandato l'invito è ancora nella chat
DUEL_SEEN_SECONDS = 12          # chi cerca un avversario conta solo se la sua pagina è ancora aperta
DUEL_SHOW_SECONDS = 15          # abbinato a caso ma mai comparso: la sfida si annulla senza sconfitta
DUEL_SEEN_EVERY = 3             # ogni quanto si annota che è ancora lì
DUEL_RESULT_SECONDS = 30 * 60   # per quanto si può rileggere una sfida finita
DUEL_XP = {"win": 40, "tie": 20, "lose": 15}
DAILY_REWARDED_DUELS = 5        # oltre si gioca per divertimento, senza XP né cibo
DUEL_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # senza 0, O, 1, I che si confondono

log = logging.getLogger("uvicorn.error")

BASE_ROSTER = {
    "sparky-bit": {"name": "SPARKY-BIT", "faction": "VOLT-TECH", "forza": 9, "velocita": 15, "strategia": 9, "level": 4, "xp": 130, "max_xp": 200, "avail_points": 2},
    "root": {"name": "ROOT", "faction": "VOLT-TECH", "forza": 7, "velocita": 11, "strategia": 14, "level": 3, "xp": 110, "max_xp": 150, "avail_points": 2},
    "kilowatt": {"name": "KILOWATT", "faction": "VOLT-TECH", "forza": 14, "velocita": 7, "strategia": 9, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "krag-core": {"name": "KRAG-CORE", "faction": "MAGMA-CORE", "forza": 15, "velocita": 6, "strategia": 9, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "blaze": {"name": "BLAZE", "faction": "MAGMA-CORE", "forza": 8, "velocita": 14, "strategia": 8, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "vulkan": {"name": "VULKAN", "faction": "MAGMA-CORE", "forza": 15, "velocita": 7, "strategia": 8, "level": 2, "xp": 40, "max_xp": 100, "avail_points": 2},
    "hornet": {"name": "HORNET", "faction": "BIO-WILD", "forza": 9, "velocita": 15, "strategia": 6, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "roxy": {"name": "ROXY", "faction": "BIO-WILD", "forza": 7, "velocita": 11, "strategia": 13, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "barkus": {"name": "BARKUS", "faction": "BIO-WILD", "forza": 14, "velocita": 7, "strategia": 9, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "cryo-spectre": {"name": "CRYO-SPECTRE", "faction": "CYBER-FROST", "forza": 7, "velocita": 11, "strategia": 12, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "blizzard": {"name": "BLIZZARD", "faction": "CYBER-FROST", "forza": 13, "velocita": 8, "strategia": 9, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
    "shiver": {"name": "SHIVER", "faction": "CYBER-FROST", "forza": 8, "velocita": 15, "strategia": 8, "level": 2, "xp": 50, "max_xp": 100, "avail_points": 2},
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def today_utc_str() -> str:
    return now_utc().strftime("%Y-%m-%d")


def seconds_since(iso_text: str) -> float | None:
    if not iso_text:
        return None
    return (now_utc() - datetime.fromisoformat(iso_text)).total_seconds()


@contextmanager
def get_conn(write: bool = False):
    """Apre il database. Con write=True blocca le altre scritture finché non ha finito:
    due richieste contemporanee non possono superare i limiti."""
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Registro delle carte vendute
# ---------------------------------------------------------------------------

class RegistryError(RuntimeError):
    pass


def _unique_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise RegistryError("Registro carte: due voci hanno lo stesso nome")
        out[key] = value
    return out


def _card_label(position: int, card_id: str) -> str:
    """Nome da mostrare negli errori. Se somiglia a una chiave si mostra solo la posizione."""
    if re.fullmatch(CARD_ID_PATTERN, card_id) and not re.search(r"[0-9A-F]{16}", card_id):
        return f"la carta n. {position} ({card_id})"
    return f"la carta n. {position}"


def parse_registry(text: str) -> dict[str, dict]:
    """Controlla ogni carta. I messaggi di errore non contengono mai le chiavi."""
    try:
        raw = json.loads(text, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as err:
        raise RegistryError(f"Registro carte: JSON non valido alla riga {err.lineno}") from None
    if not isinstance(raw, dict):
        raise RegistryError("Registro carte: deve essere un oggetto { card_id: {...} }")

    cards: dict[str, dict] = {}
    seen_keys: dict[bytes, str] = {}
    for position, (raw_id, entry) in enumerate(raw.items(), start=1):
        card_id = raw_id.strip().upper()
        label = _card_label(position, card_id)
        if card_id in cards:
            raise RegistryError(f"Registro carte: {label} compare due volte")
        if not re.fullmatch(CARD_ID_PATTERN, card_id) or re.search(r"[0-9A-F]{16}", card_id):
            raise RegistryError(f"Registro carte: {label} ha un nome non valido (da 10 a 40 lettere, numeri e trattini)")
        if not isinstance(entry, dict):
            raise RegistryError(f"Registro carte: {label} non è un oggetto")

        hero_id = str(entry.get("hero_id", "")).strip().lower()
        key_hex = str(entry.get("sdm_key_hex", "")).strip()
        stato = str(entry.get("stato", "attiva")).strip().lower()

        if hero_id not in BASE_ROSTER:
            raise RegistryError(f"Registro carte: {label} ha un hero_id sconosciuto")
        if not re.fullmatch(r"[0-9A-Fa-f]{32}", key_hex):
            raise RegistryError(f"Registro carte: {label} ha una sdm_key_hex non valida (servono 32 cifre esadecimali)")
        if stato not in ("attiva", "bloccata"):
            raise RegistryError(f"Registro carte: {label} deve avere stato attiva o bloccata")

        key = bytes.fromhex(key_hex)
        if key == bytes(16):
            raise RegistryError(f"Registro carte: {label} usa ancora la chiave di fabbrica")
        if key in seen_keys:
            raise RegistryError(f"Registro carte: {label} e {seen_keys[key]} hanno la stessa chiave")
        seen_keys[key] = label
        cards[card_id] = {"card_id": card_id, "hero_id": hero_id, "key": key, "stato": stato}
    return cards


_REGISTRY: dict = {"stamp": None, "cards": {}}


def load_card_registry(startup: bool = False) -> dict[str, dict]:
    """Rilegge il file solo se è cambiato. All'avvio un errore ferma l'API; dopo,
    un file rovinato viene segnalato nei log e resta valida l'ultima versione buona."""
    try:
        info = REGISTRY_PATH.stat()
        stamp = (info.st_mtime_ns, info.st_size)
        if startup or stamp != _REGISTRY["stamp"]:
            _REGISTRY["cards"] = parse_registry(REGISTRY_PATH.read_text(encoding="utf-8-sig"))
            _REGISTRY["stamp"] = stamp
    except (OSError, UnicodeDecodeError, RegistryError) as err:
        if startup:
            if isinstance(err, RegistryError):
                raise
            raise RegistryError(f"Registro carte non leggibile: {REGISTRY_PATH}") from None
        log.error("Registro carte non aggiornato, uso la versione precedente: %s", err)
    return _REGISTRY["cards"]


def require_registered(card_id: str) -> dict:
    entry = load_card_registry().get(card_id.strip().upper())
    if entry is None:
        raise HTTPException(status_code=404, detail="Carta non registrata")
    if entry["stato"] != "attiva":
        raise HTTPException(status_code=403, detail="Carta bloccata: contatta l'assistenza")
    return entry


# ---------------------------------------------------------------------------
# Firma del chip NTAG 424 DNA (SUN, modalità AES)
# ---------------------------------------------------------------------------

def aes_cmac(key: bytes, data: bytes) -> bytes:
    mac = CMAC(AES(key))
    mac.update(data)
    return mac.finalize()


SIGNED_CHARS = 28


def signed_text(card_id: str, counter_hex: str) -> bytes:
    """Il pezzo di link che il chip firma: i 28 caratteri subito prima della firma.

    provision_card.py configura SDMMACInputOffset 28 byte prima di SDMMACOffset, quindi
    la regola vale per tutte le carte, qualunque sia la lunghezza del nome."""
    return f"?card={card_id}&c={counter_hex}&m=".encode("ascii")[-SIGNED_CHARS:]


def sun_mac(key: bytes, counter: int, signed: bytes) -> str:
    """Firma SUN. L'UID non entra nel calcolo perché il chip non lo scrive nel link
    (SDMOptions 0x41; datasheet NXP NT4H2421Gx, 9.3.9.1)."""
    sv2 = (bytes.fromhex("3CC300010080") + counter.to_bytes(3, "little")).ljust(16, b"\x00")
    return aes_cmac(aes_cmac(key, sv2), signed)[1::2].hex().upper()


def key_tag(key: bytes) -> str:
    """Impronta della chiave, da cui la chiave non si ricava. Serve a capire se la carta
    è stata riprogrammata: in quel caso il chip riparte a contare da zero."""
    return hmac.new(key, b"aether-key-tag", hashlib.sha256).hexdigest()[:16]


def verify_scan(entry: dict, counter_hex: str | None, mac_hex: str | None) -> int:
    """Restituisce il contatore se la firma è vera, altrimenti 403. Non scrive nulla."""
    invalid = HTTPException(status_code=403, detail="Firma NFC non valida")
    if not re.fullmatch(r"[0-9A-Fa-f]{6}", counter_hex or ""):
        raise invalid
    if not re.fullmatch(r"[0-9A-Fa-f]{16}", mac_hex or ""):
        raise invalid
    counter = int(counter_hex, 16)
    received = mac_hex.upper()
    expected = sun_mac(entry["key"], counter, signed_text(entry["card_id"], counter_hex.upper()))
    if not hmac.compare_digest(expected, received):
        raise invalid
    return counter


# ---------------------------------------------------------------------------
# Token di sessione
# ---------------------------------------------------------------------------

def check_session_secret() -> bytes:
    secret = os.getenv("AETHER_SESSION_SECRET", "").strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"AETHER_SESSION_SECRET mancante o troppo corta: servono almeno {MIN_SECRET_LENGTH} caratteri casuali"
        )
    if len(set(secret)) < 10:
        raise RuntimeError("AETHER_SESSION_SECRET troppo semplice: usa un valore casuale")
    return secret.encode("utf-8")


def _sign(body: str) -> str:
    digest = hmac.new(check_session_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def create_session_token(entry: dict, counter: int) -> str:
    data = json.dumps({
        "card": entry["card_id"],
        "ctr": counter,
        "tag": key_tag(entry["key"]),
        "exp": int(now_utc().timestamp()) + SESSION_SECONDS,
    })
    body = base64.urlsafe_b64encode(data.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{body}.{_sign(body)}"


def read_session(authorization: str | None) -> dict | None:
    """Contenuto del token, oppure None se il token manca, è falso o è scaduto."""
    match = re.fullmatch(r"[Bb]earer ([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)", authorization or "")
    if not match:
        return None
    body, signature = match.groups()
    if not hmac.compare_digest(_sign(body), signature):
        return None
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if data["exp"] <= now_utc().timestamp():
        return None
    return data


def is_current_session(session: dict | None, entry: dict, card: dict) -> bool:
    """Vale solo la sessione dell'ultimo scan: ogni nuovo scan chiude quelle precedenti."""
    return (
        session is not None
        and session["card"] == entry["card_id"]
        and session["tag"] == key_tag(entry["key"]) == card["key_tag"]
        and session["ctr"] == card["verified_counter"]
    )


def tap_required() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Avvicina la carta per giocare", headers={"WWW-Authenticate": "Bearer"}
    )


def open_card(conn, entry: dict, session: dict | None) -> dict:
    """Legge la carta da modificare e controlla la sessione, nella stessa transazione della modifica."""
    if session is None:
        raise tap_required()
    if session["card"] != entry["card_id"]:
        raise HTTPException(status_code=403, detail="La sessione appartiene a un'altra carta")
    card = fetch_card(conn, entry)
    if not is_current_session(session, entry, card):
        raise tap_required()
    return card


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db():
    with get_conn(write=True) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                code TEXT PRIMARY KEY,
                hero_id TEXT NOT NULL,
                card_id TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(rooms)").fetchall()]
        if "card_id" not in cols:
            conn.execute("ALTER TABLE rooms ADD COLUMN card_id TEXT")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cards (
                card_id TEXT PRIMARY KEY,
                hero_id TEXT NOT NULL,
                forza INTEGER NOT NULL,
                velocita INTEGER NOT NULL,
                strategia INTEGER NOT NULL,
                level INTEGER NOT NULL,
                xp INTEGER NOT NULL,
                max_xp INTEGER NOT NULL,
                avail_points INTEGER NOT NULL,
                daily_trains INTEGER NOT NULL DEFAULT 0,
                last_train_date TEXT NOT NULL DEFAULT '',
                last_counter INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        c_cols = [r["name"] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
        if "daily_trains" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN daily_trains INTEGER NOT NULL DEFAULT 0")
        if "last_train_date" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN last_train_date TEXT NOT NULL DEFAULT ''")
        if "last_counter" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN last_counter INTEGER NOT NULL DEFAULT 0")
        # Fase 1. last_scan_at vuoto = la carta non ha mai avuto uno scan verificato.
        if "last_scan_at" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN last_scan_at TEXT NOT NULL DEFAULT ''")
        if "last_train_at" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN last_train_at TEXT NOT NULL DEFAULT ''")
        # Contatore verificato, separato da last_counter: la 1.6.0 può scrivere in last_counter
        # valori falsi, e tornando alla versione nuova la carta vera resterebbe bloccata.
        if "verified_counter" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN verified_counter INTEGER NOT NULL DEFAULT 0")
        # Impronta della chiave con cui è stato verificato verified_counter.
        if "key_tag" not in c_cols:
            conn.execute("ALTER TABLE cards ADD COLUMN key_tag TEXT NOT NULL DEFAULT ''")
        # Fase 2. Dalla 1.9.0 le colonne temp_boost_* non si usano più.
        for name, definition in (
            ("energy", f"INTEGER NOT NULL DEFAULT {START_ENERGY}"),
            ("energy_at", "TEXT NOT NULL DEFAULT ''"),
            ("last_fed_at", "TEXT NOT NULL DEFAULT ''"),
            ("daily_feeds", "INTEGER NOT NULL DEFAULT 0"),
            ("daily_duels", "INTEGER NOT NULL DEFAULT 0"),
            ("last_care_date", "TEXT NOT NULL DEFAULT ''"),
            ("maintained_date", "TEXT NOT NULL DEFAULT ''"),
            ("temp_boost_stat", "TEXT NOT NULL DEFAULT ''"),
            ("temp_boost_duels", "INTEGER NOT NULL DEFAULT 0"),
            ("last_gift_date", "TEXT NOT NULL DEFAULT ''"),
            ("gift_streak", "INTEGER NOT NULL DEFAULT 0"),
            ("needs_care", "INTEGER NOT NULL DEFAULT 0"),  # fase 4: 1 dopo una sconfitta
            ("title_id", "TEXT NOT NULL DEFAULT ''"),      # fase 5: titolo e cornice scelti
            ("frame_id", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in c_cols:
                conn.execute(f"ALTER TABLE cards ADD COLUMN {name} {definition}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS card_foods (
                card_id TEXT NOT NULL,
                food TEXT NOT NULL,
                qty INTEGER NOT NULL,
                PRIMARY KEY (card_id, food)
            )
            """
        )
        # Fase 5. Una riga per missione completata: la chiave impedisce di contarla due volte nello stesso giorno.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS missions (
                card_id TEXT NOT NULL,
                day TEXT NOT NULL,
                mission TEXT NOT NULL,
                done_at TEXT NOT NULL,
                PRIMARY KEY (card_id, day, mission)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS badges (
                card_id TEXT NOT NULL,
                badge TEXT NOT NULL,
                earned_at TEXT NOT NULL,
                PRIMARY KEY (card_id, badge)
            )
            """
        )
        # Fase 4. Una riga per sfida. stato: attesa, corso, finito, annullato.
        # fighter1/2 è la fotografia del campione all'inizio, rounds il diario dei round già decisi.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS duels (
                duel_id TEXT PRIMARY KEY,
                code TEXT NOT NULL,
                stato TEXT NOT NULL,
                card1 TEXT NOT NULL,
                card2 TEXT NOT NULL DEFAULT '',
                fighter1 TEXT NOT NULL DEFAULT '',
                fighter2 TEXT NOT NULL DEFAULT '',
                round INTEGER NOT NULL DEFAULT 0,
                round_at TEXT NOT NULL,
                move1 TEXT NOT NULL DEFAULT '',
                move2 TEXT NOT NULL DEFAULT '',
                hp1 INTEGER NOT NULL DEFAULT 0,
                hp2 INTEGER NOT NULL DEFAULT 0,
                rounds TEXT NOT NULL DEFAULT '[]',
                winner INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                reward1 TEXT NOT NULL DEFAULT '',
                reward2 TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        # Sfida casuale. mode: vuoto con un amico, "casuale" con chi capita. seen_at: ultima volta visto in attesa.
        d_cols = {r["name"] for r in conn.execute("PRAGMA table_info(duels)")}
        for name in ("mode", "seen_at"):
            if name not in d_cols:
                conn.execute(f"ALTER TABLE duels ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        for column in ("card1", "card2", "code"):
            conn.execute(f"CREATE INDEX IF NOT EXISTS duels_{column} ON duels ({column}, stato)")


def warn_unverified_cards():
    """Le versioni fino alla 1.6.0 creavano carte senza controlli: segnala quelle ora registrate."""
    with get_conn() as conn:
        rows = conn.execute("SELECT card_id FROM cards WHERE last_scan_at = ''").fetchall()
    registered = load_card_registry()
    old = [r["card_id"] for r in rows if r["card_id"] in registered]
    if old:
        log.warning("Carte con progressi creati prima dei controlli NFC, da verificare: %s", ", ".join(old))


def normalize_daily_counters(card: dict) -> dict:
    """A mezzanotte UTC ripartono i contatori del giorno. Energia e boost non si toccano."""
    today = today_utc_str()
    if card["last_train_date"] != today:
        card["daily_trains"] = 0
        card["last_train_date"] = today
    if card["last_care_date"] != today:
        card["daily_feeds"] = 0
        card["daily_duels"] = 0
        card["last_care_date"] = today
    return card


# ---------------------------------------------------------------------------
# Energia, umore e cura dell'eroe
# ---------------------------------------------------------------------------

def energy_now(card: dict) -> tuple[int, str]:
    """Energia attuale e momento a cui si riferisce, calcolati senza scrivere.

    Il momento avanza solo dei punti già scalati: i minuti in più restano contati e
    alimentare spesso non rallenta il consumo."""
    now = now_utc()
    if not card["energy_at"]:
        return card["energy"], now.isoformat()
    since = datetime.fromisoformat(card["energy_at"])
    lost = max(0, int((now - since).total_seconds() // ENERGY_POINT_SECONDS))
    return max(0, card["energy"] - lost), (since + timedelta(seconds=lost * ENERGY_POINT_SECONDS)).isoformat()


def add_energy(card: dict, amount: int) -> None:
    energy, energy_at = energy_now(card)
    card["energy"] = min(MAX_ENERGY, energy + amount)
    card["energy_at"] = energy_at


def is_tired(card: dict) -> bool:
    """Affaticato dopo una sconfitta o dopo tutti gli allenamenti del giorno, finché non fa manutenzione."""
    trained_out = card["daily_trains"] >= MAX_DAILY_TRAINS and card["maintained_date"] != today_utc_str()
    return bool(card["needs_care"]) or trained_out


def maintenance_energy(card: dict) -> int:
    """La vitalità si ricarica solo con la prima manutenzione del giorno: perdere apposta non conviene."""
    return MAINTENANCE_ENERGY if card["maintained_date"] != today_utc_str() else 0


def mood_of(card: dict) -> str:
    """L'umore non si salva: si calcola, così non può andare fuori sincrono."""
    if is_tired(card):
        return "Affaticato"
    energy = energy_now(card)[0]
    if energy < HUNGRY_BELOW:
        return "Affamato"
    return "Carico" if energy >= CHARGED_FROM else "In Attesa"


def next_reset() -> datetime:
    return now_utc().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)


def gift_day(card: dict) -> int:
    """Giorno di fila (1, 2, 3...) del dono di oggi. Saltare un giorno fa ripartire da 1."""
    if card["last_gift_date"] == today_utc_str():
        return card["gift_streak"]
    yesterday = (now_utc() - timedelta(days=1)).strftime("%Y-%m-%d")
    return card["gift_streak"] + 1 if card["last_gift_date"] == yesterday else 1


def gift_foods(day: int) -> dict[str, int]:
    return {"comune": GIFT_COMMON, GIFT_BONUS[(day - 1) % len(GIFT_BONUS)]: 1}


def food_info(card: dict, food: str) -> dict:
    name, icon = FACTION_FOODS[BASE_ROSTER[card["hero_id"]]["faction"]][food]
    return {"id": food, "name": name, "icon": icon, "energy": FOOD_ENERGY[food]}


def care_view(card: dict) -> dict:
    energy = energy_now(card)[0]
    return {
        "energy": energy,
        "max_energy": MAX_ENERGY,
        "mood": mood_of(card),
        "foods": [{**food_info(card, food), "qty": card["foods"].get(food, 0)} for food in FOOD_ENERGY],
        "can_feed": energy < MAX_ENERGY and any(card["foods"].values()),
        "can_claim_gift": card["last_gift_date"] != today_utc_str(),
        "gift_day": gift_day(card),
        "can_maintain": is_tired(card),
        "maintenance_energy": maintenance_energy(card),
        "after_defeat": bool(card["needs_care"]),
        "rewarded_duels_left": max(0, DAILY_REWARDED_DUELS - card["daily_duels"]),
        "next_reset_at": next_reset().isoformat(),
    }


# ---------------------------------------------------------------------------
# Missioni, medaglie e cornici: tutto contato dal server, niente arriva dal browser
# ---------------------------------------------------------------------------

def tally(conn, card: dict) -> dict:
    """Conteggi su cui si basano medaglie e cornici, letti da sfide e missioni già salvate."""
    me = card["card_id"]
    registry = load_card_registry()
    wins, random_duels, beaten = 0, 0, set()
    for duel in conn.execute(
        "SELECT card1, card2, winner, mode, rounds FROM duels WHERE stato = 'finito' AND rounds != '[]' AND (card1 = ? OR card2 = ?)",
        (me, me),
    ):
        side = 0 if duel["card1"] == me else 1
        if not any(r["moves"][side] for r in json.loads(duel["rounds"])):
            continue  # chi non ha mai scelto una mossa non ha giocato
        random_duels += duel["mode"] == "casuale"
        if duel["winner"] == side + 1:
            wins += 1
            rival = registry.get(duel["card2" if side == 0 else "card1"])
            if rival:
                beaten.add(BASE_ROSTER[rival["hero_id"]]["faction"])
    done = conn.execute("SELECT day, mission FROM missions WHERE card_id = ?", (me,)).fetchall()
    per_day = {}
    for row in done:
        per_day.setdefault(row["day"], set()).add(row["mission"])
    wanted = {m["id"] for m in MISSIONS}
    return {
        "wins": wins, "factions": len(beaten), "random": random_duels,
        "days": sum(wanted <= missions for missions in per_day.values()),
        "speciale": sum("speciale" in missions for missions in per_day.values()),
        "cura": sum("cura" in missions for missions in per_day.values()),
        "streak": gift_day(card) if card["last_gift_date"] == today_utc_str() else 0,
        "level": card["level"], "today": per_day.get(today_utc_str(), set()),
    }


def load_honors(conn, card: dict) -> None:
    card["tally"] = tally(conn, card)
    card["badges"] = {r["badge"] for r in conn.execute("SELECT badge FROM badges WHERE card_id = ?", (card["card_id"],))}


def frames_of(card: dict) -> list[str]:
    return [f["id"] for f in FRAMES if card["tally"]["days"] >= f["goal"]]


def record(conn, card: dict, *missions: str) -> dict:
    """Segna le missioni appena compiute e assegna quello che ne deriva. Restituisce solo le novità."""
    now, before, had = now_utc().isoformat(), frames_of(card), set(card["badges"])
    fresh = [m for m in missions if conn.execute(
        "INSERT OR IGNORE INTO missions (card_id, day, mission, done_at) VALUES (?, ?, ?, ?)",
        (card["card_id"], today_utc_str(), m, now),
    ).rowcount]
    card["tally"] = tally(conn, card)
    earned = [b for b in BADGES if b["id"] not in had and card["tally"][b["count"]] >= b["goal"]]
    for badge in earned:
        conn.execute(
            "INSERT OR IGNORE INTO badges (card_id, badge, earned_at) VALUES (?, ?, ?)", (card["card_id"], badge["id"], now)
        )
        card["badges"].add(badge["id"])
    new_frames = [f for f in FRAMES if f["id"] in frames_of(card) and f["id"] not in before]
    # Il primo titolo si indossa da solo. La cornice nuova prende il posto della precedente, se era in uso.
    if earned and not had:
        card["title_id"] = earned[0]["id"]
    if new_frames and card["frame_id"] == (before[-1] if before else ""):
        card["frame_id"] = new_frames[-1]["id"]
    if earned or new_frames:
        save_style(conn, card)
    return {
        "missions": [{k: m[k] for k in ("id", "icon", "name")} for m in MISSIONS if m["id"] in fresh],
        "all_missions": bool(fresh) and len(card["tally"]["today"]) == len(MISSIONS),
        "badges": [{k: b[k] for k in ("id", "icon", "title")} for b in earned],
        "frames": [{k: f[k] for k in ("id", "name")} for f in new_frames],
    }


def save_style(conn, card: dict) -> None:
    conn.execute("UPDATE cards SET title_id = :title_id, frame_id = :frame_id WHERE card_id = :card_id", card)


def style_of(card: dict) -> dict:
    """Titolo e cornice in uso. Si mostrano solo se la carta li ha davvero."""
    title = next((b["title"] for b in BADGES if b["id"] == card["title_id"] and b["id"] in card["badges"]), "")
    return {"title": title, "frame": card["frame_id"] if card["frame_id"] in frames_of(card) else ""}


def honors_view(card: dict) -> dict:
    counts = card["tally"]
    return {
        **style_of(card),
        "missions": [{**m, "done": m["id"] in counts["today"]} for m in MISSIONS],
        "mission_days": counts["days"],
        "badges": [
            {
                "id": b["id"], "icon": b["icon"], "title": b["title"], "how": b["how"], "goal": b["goal"],
                "earned": b["id"] in card["badges"], "value": min(b["goal"], counts[b["count"]]),
            }
            for b in BADGES
        ],
        "frames": [{**f, "earned": f["id"] in frames_of(card)} for f in FRAMES],
    }


def clean_stat(value: str) -> str:
    stat = value.strip().lower()
    if stat not in STATS:
        raise HTTPException(status_code=400, detail="Statistica non valida")
    return stat


def save_care(conn, card: dict) -> None:
    card["updated_at"] = now_utc().isoformat()
    conn.execute(
        """
        UPDATE cards
        SET energy = :energy, energy_at = :energy_at, last_fed_at = :last_fed_at,
            daily_feeds = :daily_feeds, daily_duels = :daily_duels,
            last_care_date = :last_care_date, maintained_date = :maintained_date,
            last_gift_date = :last_gift_date, gift_streak = :gift_streak, needs_care = :needs_care,
            updated_at = :updated_at
        WHERE card_id = :card_id
        """,
        card,
    )


def save_food(conn, card: dict, food: str) -> None:
    conn.execute(
        """
        INSERT INTO card_foods (card_id, food, qty) VALUES (?, ?, ?)
        ON CONFLICT(card_id, food) DO UPDATE SET qty = excluded.qty
        """,
        (card["card_id"], food, card["foods"][food]),
    )


def apply_xp(row_dict: dict, gained_xp: int) -> tuple[dict, bool]:
    xp = row_dict["xp"] + max(0, gained_xp)
    level = row_dict["level"]
    max_xp = row_dict["max_xp"]
    avail_points = row_dict["avail_points"]
    leveled_up = False

    while xp >= max_xp:
        xp -= max_xp
        level += 1
        max_xp += 50
        avail_points += 1
        leveled_up = True

    row_dict["xp"] = xp
    row_dict["level"] = level
    row_dict["max_xp"] = max_xp
    row_dict["avail_points"] = avail_points
    return row_dict, leveled_up


def save_xp(conn, card: dict) -> None:
    conn.execute(
        """
        UPDATE cards SET level = :level, xp = :xp, max_xp = :max_xp, avail_points = :avail_points
        WHERE card_id = :card_id
        """,
        card,
    )


def add_food(conn, card: dict, food: str, qty: int) -> int:
    """Aggiunge cibo alla dispensa e restituisce quanto ce n'è entrato."""
    before = card["foods"].get(food, 0)
    card["foods"][food] = max(before, min(MAX_FOOD, before + qty))
    save_food(conn, card, food)
    return card["foods"][food] - before


def new_card_record(entry: dict) -> dict:
    base = BASE_ROSTER[entry["hero_id"]]
    return {
        "card_id": entry["card_id"],
        "hero_id": entry["hero_id"],
        "forza": base["forza"],
        "velocita": base["velocita"],
        "strategia": base["strategia"],
        "level": base["level"],
        "xp": base["xp"],
        "max_xp": base["max_xp"],
        "avail_points": base["avail_points"],
        "daily_trains": 0,
        "last_train_date": today_utc_str(),
        "last_counter": 0,
        "updated_at": now_utc().isoformat(),
        "last_scan_at": "",
        "last_train_at": "",
        "verified_counter": 0,
        "key_tag": "",
        "energy": START_ENERGY,
        "energy_at": "",
        "last_fed_at": "",
        "daily_feeds": 0,
        "daily_duels": 0,
        "last_care_date": today_utc_str(),
        "maintained_date": "",
        "temp_boost_stat": "",
        "temp_boost_duels": 0,
        "last_gift_date": "",
        "gift_streak": 0,
        "needs_care": 0,
        "title_id": "",
        "frame_id": "",
    }


def fetch_card(conn, entry: dict) -> dict:
    """Legge la carta senza scrivere. Una carta registrata mai scansionata ha i valori iniziali."""
    row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (entry["card_id"],)).fetchone()
    card = normalize_daily_counters(dict(row)) if row else new_card_record(entry)
    card["hero_id"] = entry["hero_id"]  # l'eroe lo decide il registro, non il browser
    foods = conn.execute("SELECT food, qty FROM card_foods WHERE card_id = ?", (entry["card_id"],)).fetchall()
    card["foods"] = {f["food"]: f["qty"] for f in foods if f["food"] in FOOD_ENERGY}
    load_honors(conn, card)
    return card


def ensure_card(conn, entry: dict) -> dict:
    """Come fetch_card, ma crea la riga se manca. Da usare solo per carte registrate e verificate."""
    conn.execute(
        """
        INSERT OR IGNORE INTO cards (
            card_id, hero_id, forza, velocita, strategia, level, xp, max_xp,
            avail_points, daily_trains, last_train_date, last_counter, updated_at,
            last_scan_at, last_train_at
        )
        VALUES (
            :card_id, :hero_id, :forza, :velocita, :strategia, :level, :xp, :max_xp,
            :avail_points, :daily_trains, :last_train_date, :last_counter, :updated_at,
            :last_scan_at, :last_train_at
        )
        """,
        new_card_record(entry),
    )
    return fetch_card(conn, entry)


def card_view(card: dict, authenticated: bool) -> dict:
    hidden = {
        "last_scan_at", "last_train_at", "key_tag", "verified_counter", "last_counter",
        "energy_at", "last_fed_at", "daily_duels", "last_care_date", "maintained_date",
        "temp_boost_stat", "temp_boost_duels", "daily_feeds", "last_gift_date", "gift_streak", "needs_care",
        "title_id", "frame_id", "tally", "badges",
    }
    if not authenticated:
        hidden.add("updated_at")
    view = {k: v for k, v in card.items() if k not in hidden}
    if authenticated:
        view["last_counter"] = card["verified_counter"]
    view.update(care_view(card))
    view.update(honors_view(card))
    view["max_daily_trains"] = MAX_DAILY_TRAINS
    view["remaining_trains"] = max(0, MAX_DAILY_TRAINS - int(card["daily_trains"]))
    view["authenticated"] = authenticated
    return view


class BodyLimit:
    """Rifiuta le richieste più grandi di MAX_BODY_BYTES prima di elaborarle."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY_BYTES:
                response = JSONResponse({"detail": "Richiesta troppo grande"}, status_code=413)
                return await response(scope, receive, send)
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_session_secret()
    load_card_registry(startup=True)
    init_db()
    warn_unverified_cards()
    yield


app = FastAPI(
    title="Aether-Core API",
    version=API_VERSION,
    lifespan=lifespan,
    docs_url="/docs" if IS_DEV else None,
    redoc_url=None,
    openapi_url="/openapi.json" if IS_DEV else None,
)

ALLOWED_ORIGINS = ["https://layertap3d.com", "https://www.layertap3d.com"]

app.add_middleware(BodyLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS + (["null"] if IS_DEV else []),
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?" if IS_DEV else None,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    """Risposta fissa: quella di FastAPI ricopia i valori ricevuti e con NaN va in errore."""
    return JSONResponse({"detail": "Richiesta non valida"}, status_code=422)


class SpendPointRequest(BaseModel):
    stat: str


class FeedRequest(BaseModel):
    food: str


class StyleRequest(BaseModel):
    title: str | None = None
    frame: str | None = None


class DuelStart(BaseModel):
    code: str | None = None  # senza codice si crea una sfida, con il codice si entra in quella di un amico
    random: bool = False     # cerca chiunque stia cercando; con un codice non conta


class DuelMove(BaseModel):
    duel_id: str
    round: int
    move: str


class DuelRef(BaseModel):
    duel_id: str
    only_waiting: bool = False  # chi lascia la pagina esce dalla ricerca, ma non da una sfida già iniziata


@app.get("/health")
def health():
    return {"status": "ok", "version": API_VERSION, "maxDailyTrains": MAX_DAILY_TRAINS}


@app.get("/api/cards/{card_id}")
def read_card(
    card_id: str,
    response: Response,
    c: str | None = None,
    m: str | None = None,
    authorization: str | None = Header(default=None),
):
    """Con c e m validi apre una sessione. Senza, la carta è in sola lettura."""
    response.headers["Cache-Control"] = "no-store"
    entry = require_registered(card_id)

    if c is None and m is None:
        with get_conn() as conn:
            card = fetch_card(conn, entry)
        return card_view(card, authenticated=is_current_session(read_session(authorization), entry, card))

    counter = verify_scan(entry, c, m)
    tag = key_tag(entry["key"])
    now = now_utc().isoformat()
    with get_conn(write=True) as conn:
        card = ensure_card(conn, entry)
        # L'energia comincia a calare dal primo scan (energy_at vuoto vale "adesso").
        # Il contatore salvato vale solo per la chiave attuale. Non valgono quelli di prima della
        # fase 1, mai verificati, né quelli di una carta poi riprogrammata con una chiave nuova.
        updated = conn.execute(
            """
            UPDATE cards
            SET verified_counter = ?, last_counter = ?, last_scan_at = ?, key_tag = ?, updated_at = ?,
                energy_at = CASE WHEN energy_at = '' THEN ? ELSE energy_at END
            WHERE card_id = ? AND (verified_counter < ? OR key_tag != ?)
            """,
            (counter, counter, now, tag, now, now, entry["card_id"], counter, tag),
        ).rowcount
        if updated:
            card["verified_counter"] = counter
            card["updated_at"] = now
        else:
            age = seconds_since(card["last_scan_at"])
            if counter != card["verified_counter"] or age is None or age > SCAN_REPEAT_SECONDS:
                raise HTTPException(status_code=403, detail="Link NFC già utilizzato: avvicina di nuovo la carta")

    view = card_view(card, authenticated=True)
    view["session_token"] = create_session_token(entry, counter)
    view["session_expires_in"] = SESSION_SECONDS
    return view


@app.post("/api/cards/{card_id}/train")
def train_card(card_id: str, authorization: str | None = Header(default=None)):
    """Gli XP li decide il server: qualsiasi valore inviato dal browser viene ignorato."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    now = now_utc().isoformat()

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)

        age = seconds_since(card["last_train_at"])
        if age is not None and age < TRAIN_REPEAT_SECONDS:
            # Stesso allenamento inviato di nuovo (per esempio dopo un errore di rete): nessun nuovo premio.
            return {
                "ok": True,
                "repeated": True,
                "xpGained": TRAIN_XP,
                "leveledUp": False,
                "card": card_view(card, authenticated=True),
            }

        if int(card["daily_trains"]) >= MAX_DAILY_TRAINS:
            raise HTTPException(
                status_code=429,
                detail=f"Limite giornaliero raggiunto: massimo {MAX_DAILY_TRAINS} allenamenti al giorno",
            )

        card["daily_trains"] = int(card["daily_trains"]) + 1
        card, leveled_up = apply_xp(card, TRAIN_XP)
        card["last_train_at"] = now
        card["updated_at"] = now
        conn.execute(
            """
            UPDATE cards
            SET level = :level, xp = :xp, max_xp = :max_xp, avail_points = :avail_points,
                daily_trains = :daily_trains, last_train_date = :last_train_date,
                last_train_at = :last_train_at, updated_at = :updated_at
            WHERE card_id = :card_id
            """,
            card,
        )
        news = record(conn, card)

    return {
        "ok": True,
        "news": news,
        "repeated": False,
        "xpGained": TRAIN_XP,
        "leveledUp": leveled_up,
        "card": card_view(card, authenticated=True),
    }


@app.post("/api/cards/{card_id}/spend-point")
def spend_card_point(card_id: str, payload: SpendPointRequest, authorization: str | None = Header(default=None)):
    entry = require_registered(card_id)
    session = read_session(authorization)
    if session is None:
        raise tap_required()
    stat = clean_stat(payload.stat)

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        if card["avail_points"] <= 0:
            raise HTTPException(status_code=400, detail="Nessun punto abilità disponibile")

        if card[stat] >= MAX_STAT:
            raise HTTPException(
                status_code=400, detail=f"Statistica già al massimo ({MAX_STAT}): il punto resta disponibile"
            )

        card[stat] += 1
        card["avail_points"] -= 1
        card["updated_at"] = now_utc().isoformat()
        conn.execute(
            """
            UPDATE cards
            SET forza = :forza, velocita = :velocita, strategia = :strategia,
                avail_points = :avail_points, updated_at = :updated_at
            WHERE card_id = :card_id
            """,
            card,
        )

    return {"ok": True, "card": card_view(card, authenticated=True)}


@app.post("/api/cards/{card_id}/gift")
def claim_gift(card_id: str, authorization: str | None = Header(default=None)):
    """Dono di cibo, una volta al giorno. Serve la carta: guardare la scheda non basta."""
    entry = require_registered(card_id)
    session = read_session(authorization)

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        if card["last_gift_date"] == today_utc_str():
            raise HTTPException(status_code=429, detail="Dono di oggi già ritirato")

        day = gift_day(card)
        gift = {food: add_food(conn, card, food, qty) for food, qty in gift_foods(day).items()}
        card["gift_streak"] = day
        card["last_gift_date"] = today_utc_str()
        save_care(conn, card)
        news = record(conn, card)

    return {
        "ok": True,
        "news": news,
        "gift": [{**food_info(card, food), "qty": qty} for food, qty in gift.items()],
        "card": card_view(card, authenticated=True),
    }


@app.post("/api/cards/{card_id}/feed")
def feed_card(card_id: str, payload: FeedRequest, authorization: str | None = Header(default=None)):
    """Dà all'eroe un cibo della dispensa: ricarica l'energia, senza XP né statistiche."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    if session is None:
        raise tap_required()
    food = payload.food.strip().lower()
    if food not in FOOD_ENERGY:
        raise HTTPException(status_code=400, detail="Cibo non valido")

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        if card["foods"].get(food, 0) <= 0:
            raise HTTPException(status_code=409, detail="Questo cibo è finito")
        if energy_now(card)[0] >= MAX_ENERGY:
            raise HTTPException(status_code=409, detail="Il campione è già sazio: il cibo resta in dispensa")

        add_energy(card, FOOD_ENERGY[food])
        card["foods"][food] -= 1
        save_food(conn, card, food)
        card["daily_feeds"] += 1
        card["last_fed_at"] = now_utc().isoformat()
        save_care(conn, card)
        news = record(conn, card, "cura")

    return {"ok": True, "news": news, "card": card_view(card, authenticated=True)}


@app.post("/api/cards/{card_id}/maintenance")
def maintain_card(card_id: str, authorization: str | None = Header(default=None)):
    """Dopo una sconfitta o dopo gli allenamenti del giorno. Toglie la fatica, non concede allenamenti extra."""
    entry = require_registered(card_id)
    session = read_session(authorization)

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        if not is_tired(card):
            if card["maintained_date"] == today_utc_str():
                raise HTTPException(status_code=429, detail="Manutenzione già fatta oggi")
            raise HTTPException(
                status_code=409,
                detail=f"La manutenzione serve dopo una sconfitta o dopo {MAX_DAILY_TRAINS} allenamenti nello stesso giorno",
            )

        add_energy(card, maintenance_energy(card))
        card["needs_care"] = 0
        card["maintained_date"] = today_utc_str()
        save_care(conn, card)
        news = record(conn, card, "cura")

    return {"ok": True, "news": news, "card": card_view(card, authenticated=True)}


@app.post("/api/cards/{card_id}/style")
def choose_style(card_id: str, payload: StyleRequest, authorization: str | None = Header(default=None)):
    """Sceglie il titolo o la cornice tra quelli già guadagnati. Un testo vuoto li toglie."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        for field, wanted, known, owned in (
            ("title_id", payload.title, [b["id"] for b in BADGES], card["badges"]),
            ("frame_id", payload.frame, [f["id"] for f in FRAMES], frames_of(card)),
        ):
            if wanted is None:
                continue
            if wanted and wanted not in known:
                raise HTTPException(status_code=400, detail="Scelta non valida")
            if wanted and wanted not in owned:
                raise HTTPException(status_code=409, detail="Non l'hai ancora sbloccato")
            card[field] = wanted
        save_style(conn, card)
    return {"ok": True, "card": card_view(card, authenticated=True)}


# ---------------------------------------------------------------------------
# Duelli: il browser manda solo la mossa, il resto lo decide il server
# ---------------------------------------------------------------------------

def duel_fighter(card: dict) -> dict:
    """Fotografia del campione all'inizio della sfida: punti o cibi usati dopo non contano."""
    stat, needed = SPECIAL_NEEDS[card["hero_id"]]
    base = BASE_ROSTER[card["hero_id"]]
    return {
        "hero": card["hero_id"], "name": base["name"], "level": card["level"], "mood": mood_of(card),
        **{name: card[name] for name in STATS}, "special_boosted": card[stat] >= needed,
        **style_of(card),
    }


def strike(fighter: dict, move: str, other: str) -> tuple[int, float]:
    """Danno e vantaggio di una mossa contro la mossa dell'avversario (vuota se non ha scelto)."""
    if move == "speciale":
        power = 18 + sum(fighter[name] for name in STATS) / len(STATS) * 1.1
        power *= SPECIAL_BOOST if fighter["special_boosted"] else 1
    else:
        power = 10 + fighter[move] * 1.1
    edge = EDGE_WIN if BEATS.get(move) == other and other else EDGE_LOSE if BEATS.get(other) == move else 1.0
    return int(power * edge * MOOD_FACTOR[fighter["mood"]] + 0.5), edge


def play_round(number: int, fighters: list[dict], moves: list[str], hp: list[int]) -> dict:
    """Decide un round. Colpisce per primo chi ha il vantaggio, altrimenti il più veloce."""
    speed = [f["velocita"] for f in fighters]
    if BEATS.get(moves[0]) == moves[1] and moves[1]:
        first = 0
    elif BEATS.get(moves[1]) == moves[0] and moves[0]:
        first = 1
    elif speed[0] != speed[1]:
        first = 0 if speed[0] > speed[1] else 1
    else:
        first = (number + 1) % 2  # stessa velocità: una volta per uno
    left, hits = list(hp), []
    for side in (first, 1 - first):
        if not moves[side] or left[side] <= 0:
            continue
        damage, edge = strike(fighters[side], moves[side], moves[1 - side])
        left[1 - side] = max(0, left[1 - side] - damage)
        hits.append({"side": side + 1, "move": moves[side], "dmg": damage, "edge": edge, "hp": left[1 - side]})
    return {"n": number, "moves": moves, "hits": hits, "hp": left}


def duel_card(conn, card_id: str) -> dict | None:
    """Carta di un partecipante, anche se nel frattempo è stata bloccata (in quel caso niente premi)."""
    entry = load_card_registry().get(card_id)
    return fetch_card(conn, entry) if entry and entry["stato"] == "attiva" else None


def pay_duel(conn, card_id: str, result: str, played: bool, moves: list[str]) -> dict:
    """Premi e conseguenze di una sfida finita. Si chiama una volta sola, nella transazione che la chiude."""
    reward = {"xp": 0, "leveled_up": False, "food": None, "needs_care": False, "limited": False}
    card = duel_card(conn, card_id)
    if card is None:
        return reward
    if played and card["daily_duels"] < DAILY_REWARDED_DUELS:
        reward["xp"] = DUEL_XP[result]
        card, reward["leveled_up"] = apply_xp(card, reward["xp"])
        save_xp(conn, card)
        if result != "lose":
            reward["food"] = {**food_info(card, "comune"), "qty": add_food(conn, card, "comune", 1)}
    elif played:
        reward["limited"] = True
    if played:
        card["daily_duels"] += 1
    if result == "lose":
        card["needs_care"] = 1
        reward["needs_care"] = True
    save_care(conn, card)
    # Contano le mosse fatte davvero: entrare e uscire non completa nessuna missione.
    done = (["sfida"] if moves else []) + (["speciale"] if "speciale" in moves else [])
    reward["news"] = record(conn, card, *done)
    return reward


def finish_duel(conn, duel: dict, winner: int, reason: str) -> None:
    """winner: 1 o 2, 0 per il pareggio. Senza nemmeno un round giocato non ci sono premi."""
    duel.update(stato="finito", winner=winner, reason=reason)
    played = any(r["hits"] for r in duel["rounds"])
    save_duel(conn, duel)  # prima dei premi: le medaglie contano le sfide già salvate
    for side in (1, 2):
        moves = [r["moves"][side - 1] for r in duel["rounds"] if r["moves"][side - 1]]
        result = "tie" if winner == 0 else "win" if winner == side else "lose"
        duel[f"reward{side}"] = pay_duel(conn, duel[f"card{side}"], result, played, moves)


def close_round(conn, duel: dict, now: datetime) -> None:
    """Decide il round in corso con le mosse arrivate e apre il successivo o chiude la sfida."""
    moves = [duel["move1"], duel["move2"]]
    if not any(moves):
        duel.update(stato="annullato", reason="tempo")
        return
    entry = play_round(duel["round"], [duel["fighter1"], duel["fighter2"]], moves, [duel["hp1"], duel["hp2"]])
    before = duel["rounds"][-1]["moves"] if duel["rounds"] else ["-", "-"]
    duel["rounds"].append(entry)
    duel["hp1"], duel["hp2"] = entry["hp"]
    duel.update(move1="", move2="", round_at=now.isoformat())
    absent = next((side for side in (0, 1) if not moves[side] and not before[side]), None)
    if 0 in entry["hp"]:
        finish_duel(conn, duel, 2 if duel["hp1"] == 0 else 1, "ko")
    elif absent is not None:  # due round di fila senza scegliere: ha lasciato la sfida
        finish_duel(conn, duel, 2 - absent, "assente")
    elif duel["round"] >= DUEL_ROUNDS:
        finish_duel(conn, duel, 0 if duel["hp1"] == duel["hp2"] else 1 if duel["hp1"] > duel["hp2"] else 2, "punti")
    else:
        duel["round"] += 1


def duel_deadline(duel: dict) -> datetime:
    if duel["stato"] == "attesa":
        seconds = DUEL_WAIT_SECONDS
    else:
        seconds = DUEL_FIRST_MOVE_SECONDS if duel["round"] == 1 and not duel["mode"] else DUEL_MOVE_SECONDS
    return datetime.fromisoformat(duel["round_at"]) + timedelta(seconds=seconds)


def is_open(duel: dict) -> bool:
    return duel["stato"] in ("attesa", "corso")


def is_ghost(duel: dict) -> bool:
    """Sfida casuale in cui chi era in coda non si è mai fatto vivo dopo l'abbinamento."""
    if duel["stato"] != "corso" or not duel["mode"] or duel["seen_at"]:
        return False
    return now_utc() >= datetime.fromisoformat(duel["round_at"]) + timedelta(seconds=DUEL_SHOW_SECONDS)


def is_late(duel: dict | None) -> bool:
    return bool(duel) and is_open(duel) and (is_ghost(duel) or now_utc() >= duel_deadline(duel))


def read_duel(row) -> dict:
    duel = dict(row)
    for name in ("fighter1", "fighter2", "rounds", "reward1", "reward2"):
        duel[name] = json.loads(duel[name]) if duel[name] else None
    return duel


def save_duel(conn, duel: dict) -> None:
    flat = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v or "" for k, v in duel.items()}
    for name in ("round", "hp1", "hp2", "winner"):
        flat[name] = duel[name]
    flat["updated_at"] = now_utc().isoformat()
    conn.execute(
        """
        UPDATE duels
        SET stato = :stato, card2 = :card2, fighter1 = :fighter1, fighter2 = :fighter2, round = :round,
            round_at = :round_at, move1 = :move1, move2 = :move2, hp1 = :hp1, hp2 = :hp2, rounds = :rounds,
            winner = :winner, reason = :reason, reward1 = :reward1, reward2 = :reward2, updated_at = :updated_at
        WHERE duel_id = :duel_id
        """,
        flat,
    )


def find_duel(conn, card_id: str, duel_id: str | None = None) -> dict | None:
    """La sfida aperta della carta, oppure quella indicata se la carta vi partecipa."""
    if duel_id is None:
        row = conn.execute(
            """
            SELECT * FROM duels WHERE (card1 = ? OR card2 = ?) AND stato IN ('attesa', 'corso')
            ORDER BY created_at DESC LIMIT 1
            """,
            (card_id, card_id),
        ).fetchone()
    elif not re.fullmatch(r"[0-9a-f]{24}", duel_id):
        return None
    else:
        row = conn.execute(
            "SELECT * FROM duels WHERE duel_id = ? AND (card1 = ? OR card2 = ?)", (duel_id, card_id, card_id)
        ).fetchone()
    return read_duel(row) if row else None


def catch_up(conn, duel: dict | None) -> dict | None:
    """Applica i tempi scaduti. Nessun orologio in sottofondo: si fa alla prima lettura."""
    late = is_late(duel)
    while is_late(duel):
        if duel["stato"] == "attesa":
            duel.update(stato="annullato", reason="scaduta")
        elif is_ghost(duel):
            duel.update(stato="annullato", reason="fantasma")
        else:
            close_round(conn, duel, duel_deadline(duel))
    if late:
        save_duel(conn, duel)
    return duel


def duel_view(duel: dict | None, card_id: str) -> dict:
    """La sfida vista da una delle due carte. La mossa dell'avversario compare solo a round deciso."""
    if duel is None:
        return {"duel": None}
    me = 1 if duel["card1"] == card_id else 2
    foe = 3 - me

    def fighter(side: int) -> dict | None:
        data = duel[f"fighter{side}"]
        if not data:
            return None
        used = any(r["moves"][side - 1] == "speciale" for r in duel["rounds"])
        if side == foe:  # dell'altro si dice solo quello che la pagina mostra
            data = {name: data.get(name, "") for name in ("hero", "name", "level", "mood", "title", "frame")}
        return {**data, "hp": duel[f"hp{side}"], "special_used": used, "ready": bool(duel[f"move{side}"])}

    view = {
        "id": duel["duel_id"], "code": "" if duel["mode"] else duel["code"], "random": bool(duel["mode"]), "status": duel["stato"], "round": duel["round"],
        "max_rounds": DUEL_ROUNDS, "full_hp": DUEL_HP, "me": fighter(me), "foe": fighter(foe),
        "rounds": [
            {
                "n": r["n"], "my_move": r["moves"][me - 1], "foe_move": r["moves"][foe - 1],
                "hits": [{**{k: v for k, v in h.items() if k != "side"}, "mine": h["side"] == me} for h in r["hits"]],
            }
            for r in duel["rounds"]
        ],
        "seconds_left": max(0, int((duel_deadline(duel) - now_utc()).total_seconds())) if is_open(duel) else 0,
        "result": None, "reason": duel["reason"], "reward": None,
    }
    if duel["stato"] == "finito":
        view["result"] = "tie" if duel["winner"] == 0 else "win" if duel["winner"] == me else "lose"
        view["reward"] = duel[f"reward{me}"]
    return {"duel": view}


def new_duel_code(conn) -> str:
    while True:
        code = "".join(secrets.choice(DUEL_CODE_CHARS) for _ in range(5))
        if not conn.execute("SELECT 1 FROM duels WHERE code = ? AND stato = 'attesa'", (code,)).fetchone():
            return code


def new_duel(conn, card_id: str, mode: str = "") -> dict:
    duel_id, now = secrets.token_hex(12), now_utc().isoformat()
    conn.execute(
        """
        INSERT INTO duels (duel_id, code, stato, card1, round_at, created_at, updated_at, mode, seen_at)
        VALUES (?, ?, 'attesa', ?, ?, ?, ?, ?, ?)
        """,
        (duel_id, new_duel_code(conn), card_id, now, now, now, mode, now),
    )
    return find_duel(conn, card_id, duel_id)


def cancel_wait(conn, duel: dict | None, reason: str) -> None:
    """Chiude una sfida ancora senza avversario."""
    if duel and duel["stato"] == "attesa":
        duel.update(stato="annullato", reason=reason)
        save_duel(conn, duel)


def join_duel(conn, duel: dict, rival: dict, card: dict) -> dict:
    """La carta entra nella sfida aperta dal rivale: da qui parte il primo round."""
    duel.update(
        stato="corso", card2=card["card_id"], fighter1=duel_fighter(rival), fighter2=duel_fighter(card),
        round=1, round_at=now_utc().isoformat(), hp1=DUEL_HP, hp2=DUEL_HP,
    )
    save_duel(conn, duel)
    if duel["mode"]:  # chi era in coda deve ancora farsi vivo
        set_seen(conn, duel, "")
    return duel


def set_seen(conn, duel: dict, when: str) -> None:
    duel["seen_at"] = when
    conn.execute("UPDATE duels SET seen_at = ? WHERE duel_id = ?", (when, duel["duel_id"]))


def needs_seen(duel: dict | None, card_id: str) -> bool:
    return bool(duel) and duel["stato"] == "corso" and bool(duel["mode"]) and not duel["seen_at"] and duel["card1"] == card_id


def match_random(conn, card: dict, own: dict | None) -> dict | None:
    """Abbina la carta a chi sta cercando in questo momento: prima chi non ha già incontrato oggi, poi il livello più vicino."""
    me, now = card["card_id"], now_utc()
    rows = conn.execute(
        """
        SELECT * FROM duels WHERE stato = 'attesa' AND mode = 'casuale' AND card1 != ? AND seen_at >= ?
        ORDER BY created_at LIMIT 50
        """,
        (me, (now - timedelta(seconds=DUEL_SEEN_SECONDS)).isoformat()),
    ).fetchall()
    best = None
    for row in rows:
        duel = read_duel(row)
        rival = None if is_late(duel) else duel_card(conn, duel["card1"])
        if rival is None:
            continue
        met = conn.execute(
            """
            SELECT COUNT(*) FROM duels WHERE stato = 'finito' AND created_at >= ?
            AND ((card1 = ? AND card2 = ?) OR (card1 = ? AND card2 = ?))
            """,
            (now.date().isoformat(), me, duel["card1"], duel["card1"], me),
        ).fetchone()[0]
        rank = (met, abs(rival["level"] - card["level"]))
        if best is None or rank < best[0]:
            best = (rank, duel, rival)
    if best is None:
        return None
    cancel_wait(conn, own, "abbinata")
    return join_duel(conn, best[1], best[2], card)


@app.post("/api/cards/{card_id}/duel")
def start_duel(card_id: str, payload: DuelStart, authorization: str | None = Header(default=None)):
    """Crea una sfida, entra in quella di un amico o cerca un avversario. Una carta ha una sola sfida aperta alla volta."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    code = (payload.code or "").strip().upper()
    mode = "casuale" if payload.random and not code else ""

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        me = entry["card_id"]
        current = catch_up(conn, find_duel(conn, me))
        if current and not is_open(current):
            current = None
        if current and current["stato"] == "corso":
            if needs_seen(current, me):
                set_seen(conn, current, now_utc().isoformat())
            return duel_view(current, me)  # sfida già iniziata: si riprende da dov'era

        if not code:
            found = match_random(conn, card, current) if mode else None
            if found is None and current and current["mode"] == mode:
                set_seen(conn, current, now_utc().isoformat())
                found = current
            if found is None:
                cancel_wait(conn, current, "ritirata")
                found = new_duel(conn, me, mode)
            return duel_view(found, me)

        if current and not current["mode"] and code == current["code"]:
            return duel_view(current, me)
        row = None
        if re.fullmatch(f"[{DUEL_CODE_CHARS}]{{5}}", code):
            row = conn.execute("SELECT * FROM duels WHERE code = ? AND stato = 'attesa' AND mode = ''", (code,)).fetchone()
        duel = catch_up(conn, read_duel(row)) if row else None
        rival = duel_card(conn, duel["card1"]) if duel and duel["stato"] == "attesa" else None
        if rival is not None:
            cancel_wait(conn, current, "ritirata")  # aveva una sfida propria ancora senza avversario
            return duel_view(join_duel(conn, duel, rival, card), me)
    # Fuori dalla transazione: quello che è scaduto resta salvato come scaduto.
    raise HTTPException(status_code=404, detail="Sfida non trovata: controlla il codice o chiedine uno nuovo")


def is_searching(duel: dict | None) -> bool:
    return bool(duel) and duel["stato"] == "attesa" and duel["mode"] == "casuale"


@app.get("/api/cards/{card_id}/duel")
def read_card_duel(
    card_id: str, response: Response, duel_id: str | None = None, authorization: str | None = Header(default=None)
):
    response.headers["Cache-Control"] = "no-store"
    entry = require_registered(card_id)
    session = read_session(authorization)
    me = entry["card_id"]
    with get_conn() as conn:
        open_card(conn, entry, session)
        duel = find_duel(conn, me, duel_id)
        # Mentre cercava è stato abbinato a chi cercava già: si segue la sfida nuova.
        if duel and duel["reason"] == "abbinata":
            duel = find_duel(conn, me) or duel
    if is_late(duel) or needs_seen(duel, me) or (is_searching(duel) and seconds_since(duel["seen_at"]) >= DUEL_SEEN_EVERY):
        with get_conn(write=True) as conn:
            card = open_card(conn, entry, session)
            duel = catch_up(conn, find_duel(conn, me, duel["duel_id"]))
            if is_searching(duel):
                # Due che cercano possono non essersi visti al primo colpo: si riprova a ogni passaggio.
                set_seen(conn, duel, now_utc().isoformat())
                duel = match_random(conn, card, duel) or duel
            elif needs_seen(duel, me):
                set_seen(conn, duel, now_utc().isoformat())
    if duel and not is_open(duel) and (duel_id is None or seconds_since(duel["updated_at"]) > DUEL_RESULT_SECONDS):
        duel = None
    return duel_view(duel, me)


@app.post("/api/cards/{card_id}/duel/move")
def play_duel_move(card_id: str, payload: DuelMove, authorization: str | None = Header(default=None)):
    """Registra la mossa del round. Ripetere la stessa richiesta non cambia nulla."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    if payload.move not in DUEL_MOVES:
        raise HTTPException(status_code=400, detail="Mossa non valida")

    with get_conn(write=True) as conn:
        open_card(conn, entry, session)
        me = entry["card_id"]
        duel = catch_up(conn, find_duel(conn, me, payload.duel_id))
        if duel is None:
            raise HTTPException(status_code=404, detail="Sfida non trovata")
        side = 1 if duel["card1"] == me else 2
        if duel["stato"] == "corso" and payload.round == duel["round"] and not duel[f"move{side}"]:
            used = any(r["moves"][side - 1] == "speciale" for r in duel["rounds"])
            if payload.move == "speciale" and used:
                raise HTTPException(status_code=409, detail="Speciale già usata in questa sfida")
            if needs_seen(duel, me):
                set_seen(conn, duel, now_utc().isoformat())
            duel[f"move{side}"] = payload.move
            if duel["move1"] and duel["move2"]:
                close_round(conn, duel, now_utc())
            save_duel(conn, duel)
        # Round già deciso o mossa già mandata: si risponde con lo stato vero.
        return duel_view(duel, me)


@app.post("/api/cards/{card_id}/duel/leave")
def leave_duel(card_id: str, payload: DuelRef, authorization: str | None = Header(default=None)):
    """Prima dell'avversario annulla la sfida, dopo vale come sconfitta."""
    entry = require_registered(card_id)
    session = read_session(authorization)
    with get_conn(write=True) as conn:
        open_card(conn, entry, session)
        me = entry["card_id"]
        duel = catch_up(conn, find_duel(conn, me, payload.duel_id))
        if duel is None:
            raise HTTPException(status_code=404, detail="Sfida non trovata")
        if duel["stato"] == "attesa":
            duel.update(stato="annullato", reason="ritirata")
            save_duel(conn, duel)
        elif duel["stato"] == "corso" and payload.only_waiting:
            return duel_view(None, me)  # non si mostra l'avversario a chi non si è ancora fatto vivo
        elif duel["stato"] == "corso":
            finish_duel(conn, duel, 2 if duel["card1"] == me else 1, "ritirata")
            save_duel(conn, duel)
        return duel_view(duel, me)
