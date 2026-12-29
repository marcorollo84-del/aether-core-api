"""Aether-Core API 1.9.0 (cibi delle fazioni e dono giornaliero).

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
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.algorithms import AES
from cryptography.hazmat.primitives.cmac import CMAC
from fastapi import Body, FastAPI, Header, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

API_VERSION = "1.9.0"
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
MAX_ROOMS_IN_MEMORY = 500      # oltre, si dimentica la stanza più vecchia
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
MAX_ROOM_NESTING = 5            # lo stato di una stanza è quasi piatto

log = logging.getLogger("uvicorn.error")

ROOM_DUELS: dict[str, dict] = {}
ROOM_STATES: dict[str, dict] = {}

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
        # Fase 2. daily_duels serve dalla fase 4; dalla 1.9.0 le colonne temp_boost_* non si usano più.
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
    return card["daily_trains"] >= MAX_DAILY_TRAINS and card["maintained_date"] != today_utc_str()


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
        "next_reset_at": next_reset().isoformat(),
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
            last_gift_date = :last_gift_date, gift_streak = :gift_streak,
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
    }


def fetch_card(conn, entry: dict) -> dict:
    """Legge la carta senza scrivere. Una carta registrata mai scansionata ha i valori iniziali."""
    row = conn.execute("SELECT * FROM cards WHERE card_id = ?", (entry["card_id"],)).fetchone()
    card = normalize_daily_counters(dict(row)) if row else new_card_record(entry)
    card["hero_id"] = entry["hero_id"]  # l'eroe lo decide il registro, non il browser
    foods = conn.execute("SELECT food, qty FROM card_foods WHERE card_id = ?", (entry["card_id"],)).fetchall()
    card["foods"] = {f["food"]: f["qty"] for f in foods if f["food"] in FOOD_ENERGY}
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
        "temp_boost_stat", "temp_boost_duels", "daily_feeds", "last_gift_date", "gift_streak",
    }
    if not authenticated:
        hidden.add("updated_at")
    view = {k: v for k, v in card.items() if k not in hidden}
    if authenticated:
        view["last_counter"] = card["verified_counter"]
    view.update(care_view(card))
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


class RoomCreate(BaseModel):
    code: str = Field(..., min_length=3, max_length=16)
    heroId: str = Field(..., min_length=2, max_length=40)
    cardId: str | None = None


class DuelResult(BaseModel):
    p1: str
    p2: str
    p1CardId: str | None = None
    p2CardId: str | None = None
    p1Move: str
    p2Move: str
    power1: int
    power2: int
    winner: str
    timestamp: str


class SpendPointRequest(BaseModel):
    stat: str


class FeedRequest(BaseModel):
    food: str


@app.get("/health")
def health():
    return {"status": "ok", "version": API_VERSION, "maxDailyTrains": MAX_DAILY_TRAINS}


def clean_room_code(code: str) -> str:
    clean = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,16}", clean):
        raise HTTPException(status_code=422, detail="Codice stanza non valido")
    return clean


def clean_room_hero(value) -> str:
    hero_id = value.strip().lower() if isinstance(value, str) else ""
    if hero_id not in BASE_ROSTER:
        raise HTTPException(status_code=422, detail="Eroe non valido")
    return hero_id


def clean_room_card(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9_-]{1,40}", value.strip().upper()):
        raise HTTPException(status_code=422, detail="Carta non valida")
    return value.strip().upper()


def nested_deeper_than(value, limit: int) -> bool:
    if not isinstance(value, (dict, list)):
        return False
    if limit == 0:
        return True
    items = value.values() if isinstance(value, dict) else value
    return any(nested_deeper_than(item, limit - 1) for item in items)


def room_state_size(state: dict) -> int:
    """Dimensione dello stato. Rifiuta ciò che poi non si potrebbe rispedire ai giocatori."""
    try:
        if nested_deeper_than(state, MAX_ROOM_NESTING):
            raise ValueError
        return len(json.dumps(state, allow_nan=False, ensure_ascii=False).encode("utf-8"))
    except ValueError:
        raise HTTPException(status_code=422, detail="Stato della stanza non valido") from None


def remember_room(store: dict, code: str, value: dict) -> None:
    store.pop(code, None)
    store[code] = value
    while len(store) > MAX_ROOMS_IN_MEMORY:
        store.pop(next(iter(store)), None)


@app.post("/api/rooms")
def create_or_update_room(payload: RoomCreate):
    code = clean_room_code(payload.code)
    hero_id = clean_room_hero(payload.heroId)
    card_id = clean_room_card(payload.cardId)
    now = now_utc().isoformat()

    with get_conn(write=True) as conn:
        conn.execute(
            """
            INSERT INTO rooms (code, hero_id, card_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                hero_id = excluded.hero_id,
                card_id = excluded.card_id,
                created_at = excluded.created_at
            """,
            (code, hero_id, card_id, now),
        )

    state = {
        **ROOM_STATES.get(code, {}),
        "code": code,
        "p1Id": hero_id,
        "p1Card": card_id,
        "updatedAt": now,
    }
    remember_room(ROOM_STATES, code, state)
    return {"ok": True, "code": code, "heroId": hero_id, "cardId": card_id, "state": state}


@app.get("/api/rooms/{code}")
def get_room(code: str):
    clean_code = code.strip().upper()
    live_state = ROOM_STATES.get(clean_code)

    with get_conn() as conn:
        row = conn.execute(
            "SELECT code, hero_id, card_id, created_at FROM rooms WHERE code = ?",
            (clean_code,),
        ).fetchone()

    if not row and not live_state:
        raise HTTPException(status_code=404, detail="Stanza non trovata")

    base_hero = live_state.get("p1Id") if live_state else row["hero_id"]
    base_card = live_state.get("p1Card") if live_state else row["card_id"]
    created_at = row["created_at"] if row else live_state.get("updatedAt", now_utc().isoformat())

    return {
        "code": clean_code,
        "heroId": base_hero,
        "cardId": base_card,
        "createdAt": created_at,
        "state": live_state,
    }


@app.post("/api/rooms/{code}/state")
def set_room_state(code: str, payload: dict = Body(...)):
    clean_code = clean_room_code(code)
    now = now_utc().isoformat()
    existing = ROOM_STATES.get(clean_code, {})
    merged = {**existing, **payload, "code": clean_code, "updatedAt": payload.get("updatedAt") or now}
    if room_state_size(merged) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Stanza troppo grande")

    p1_id = clean_room_hero(merged.get("p1Id") or "roxy")
    p1_card = clean_room_card(merged.get("p1Card"))
    remember_room(ROOM_STATES, clean_code, merged)
    with get_conn(write=True) as conn:
        conn.execute(
            """
            INSERT INTO rooms (code, hero_id, card_id, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                hero_id = excluded.hero_id,
                card_id = excluded.card_id
            """,
            (clean_code, p1_id, p1_card, now),
        )

    return {"ok": True, "code": clean_code, "state": merged}


@app.post("/api/rooms/{code}/duel")
def save_room_duel(code: str, payload: DuelResult, authorization: str | None = Header(default=None)):
    """Registra il risultato mostrato dal browser. Non assegna XP: il vincitore qui lo
    dichiara il browser, quindi gli XP tornano quando il duello lo calcola il server (fase 4)."""
    session = read_session(authorization)
    if session is None:
        raise tap_required()
    entry = require_registered(session["card"])
    clean_code = clean_room_code(code)
    p1_card, p2_card = clean_room_card(payload.p1CardId), clean_room_card(payload.p2CardId)
    if entry["card_id"] not in (p1_card, p2_card):
        raise HTTPException(status_code=403, detail="La sessione appartiene a un'altra carta")

    with get_conn(write=True) as conn:
        open_card(conn, entry, session)
        conn.execute(
            """
            INSERT OR IGNORE INTO rooms (code, hero_id, card_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (clean_code, clean_room_hero(payload.p1), p1_card, now_utc().isoformat()),
        )

    duel = payload.model_dump()
    remember_room(ROOM_DUELS, clean_code, duel)
    return {"ok": True, "code": clean_code, "duel": duel, "xpGained": 0}


@app.get("/api/rooms/{code}/duel")
def get_room_duel(code: str):
    clean_code = code.strip().upper()
    duel = ROOM_DUELS.get(clean_code)
    return {"code": clean_code, "duel": duel}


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

    return {
        "ok": True,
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
        gift = gift_foods(day)
        for food, qty in gift.items():
            card["foods"][food] = min(MAX_FOOD, card["foods"].get(food, 0) + qty)
            save_food(conn, card, food)
        card["gift_streak"] = day
        card["last_gift_date"] = today_utc_str()
        save_care(conn, card)

    return {
        "ok": True,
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

    return {"ok": True, "card": card_view(card, authenticated=True)}


@app.post("/api/cards/{card_id}/maintenance")
def maintain_card(card_id: str, authorization: str | None = Header(default=None)):
    """Una al giorno, dopo gli allenamenti. Toglie la fatica ma non concede allenamenti extra."""
    entry = require_registered(card_id)
    session = read_session(authorization)

    with get_conn(write=True) as conn:
        card = open_card(conn, entry, session)
        if card["maintained_date"] == today_utc_str():
            raise HTTPException(status_code=429, detail="Manutenzione già fatta oggi")
        if not is_tired(card):
            raise HTTPException(
                status_code=409, detail=f"La manutenzione serve dopo {MAX_DAILY_TRAINS} allenamenti nello stesso giorno"
            )

        add_energy(card, MAINTENANCE_ENERGY)
        card["maintained_date"] = today_utc_str()
        save_care(conn, card)

    return {"ok": True, "card": card_view(card, authenticated=True)}
