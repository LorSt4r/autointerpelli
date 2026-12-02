"""Logica pura di classificazione, matching classi di concorso, filtro geografico ed estrazione metadati."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Iterable

# --- Segnali candidatura / esclusione interpello ---

_POSITIVE_RE = re.compile(
    r"\binterpell[oi]\b"
    r"|ricerca\s+(?:di\s+)?supplent\w*"
    r"|reperimento\s+(?:di\s+)?(?:personale\s+)?docent\w*"
    r"|avviso\s+(?:di\s+)?(?:disponibilit[àa]|supplenz\w*)"
    r"|manifestazione\s+di\s+interesse.*?(?:docent\w*|supplenz\w*)"
    r"|\bsupplenz[ae]\s+(?:breve|temporanea|annuale|fino\s+al|su\s+posto|primaria|infanzia|sostegno|docent\w*|c\.?d\.?c\.?|classe)",
    re.I,
)

_EXPLICIT_NOTICE_RE = re.compile(
    r"\b(?:avviso|bando)\s+(?:di\s+)?interpell[oi]\b",
    re.I,
)

_POST_SELECTION_RE = re.compile(
    r"\bindividuazion[ei]\b"
    r"|\bindividua\b"
    r"|decreto\s+di\s+individuazion\w*"
    r"|contratto\s+(?:di\s+lavoro|di\s+supplenza)"
    r"|presa\s+di\s+servizio"
    r"|esit[oi]\s+interpell\w*"
    r"|graduatoria\b"
    r"|proroga\s+supplenza"
    r"|conferimento\s+incarico\s+a\b"
    r"|nomina\s+(?:supplent\w*|da\s+interpell\w*)"
    r"|regolamento\s+(?:per\s+gli\s+|sugli\s+)?interpell\w*"
    r"|criteri\s+(?:di\s+)?graduazion\w*"
    r"|^allegato[\s\-]*\d*[\s\-]*interpell\w*$"
    r"|\bmodell[oi]\s+(?:di\s+)?domanda\b"
    r"|\bdetermine?\b"
    r"|liquidazione\b",
    re.I,
)

_ATA_RE = re.compile(
    r"personale\s+ata\b"
    r"|collaboratore\s+scolastic\w*"
    r"|assistente\s+amministrativ\w*"
    r"|assistente\s+tecnic\w*"
    r"|\bdsga\b",
    re.I,
)

# --- Classi di concorso ---

_CODE_PATTERNS: dict[str, re.Pattern[str]] = {
    "EEEE": re.compile(r"\be[\s\-\.]?eee\b", re.I),
    "ADEE": re.compile(r"\bad[\s\-\.]?ee\b", re.I),
    "ADSS": re.compile(r"\bad[\s\-\.]?ss\b", re.I),
    "A011": re.compile(
        r"\ba[\-\.]?0?11\b"
        r"|\bas[\-\.]?0?11\b"
        r"|\ba\s+011\b"
        r"|(?<!fino\s)(?<!sino\s)(?<!da\s)\ba\s+11\b(?!\s*(?:ore|h\b|giorni|mesi|settiman|anni|dicembre|novembre|ottobre|settembre|gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto))"
        r"|(?:classe(?:\s+di\s+concorso)?|c\.?d\.?c\.?)\s*[:\-]?\s*a(?:s)?\s+11\b",
        re.I,
    ),
    "A012": re.compile(
        r"\ba[\-\.]?0?12\b"
        r"|\bas[\-\.]?0?12\b"
        r"|\ba\s+012\b"
        r"|(?<!fino\s)(?<!sino\s)(?<!da\s)\ba\s+12\b(?!\s*(?:ore|h\b|giorni|mesi|settiman|anni|dicembre|novembre|ottobre|settembre|gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto))"
        r"|(?:classe(?:\s+di\s+concorso)?|c\.?d\.?c\.?)\s*[:\-]?\s*a(?:s)?\s+12\b",
        re.I,
    ),
}

_ALL_CDC_RE = re.compile(
    r"\b("
    r"a[\-\.]?\d{2,3}"
    r"|a[a-z][\-\.]?\d{2}"
    r"|a[a-z]2[a-z]"
    r"|b[\-\.]?\d{2,3}"
    r"|b[a-z][\-\.]?\d{2}"
    r"|ad(?:ss|mm|ee|aa)"
    r"|eeee|aaaa|eeil|eeeh|eeec"
    r"|ar\d{2}"
    r")\b",
    re.I,
)

_PRIMARIA_COMUNE_RE = re.compile(
    r"(?:scuola\s+)?primaria.{0,60}(?:posto\s+comune|posti\s+comuni|docente\s+comune)"
    r"|(?:posto\s+comune|posti\s+comuni|docente\s+comune).{0,60}(?:scuola\s+)?primaria",
    re.I,
)

_PRIMARIA_SOSTEGNO_RE = re.compile(
    r"(?:scuola\s+)?primaria.{0,60}sostegno"
    r"|sostegno.{0,60}(?:scuola\s+)?primaria",
    re.I,
)

_SECONDARIA2_SOSTEGNO_RE = re.compile(
    r"(?:secondaria\s+(?:di\s+)?(?:secondo|ii|2[°o]?)\s+grado|scuol[ae]\s+superior[ei]|istitut[oi]\s+superior[ei]).{0,60}sostegno"
    r"|sostegno.{0,60}(?:secondaria\s+(?:di\s+)?(?:secondo|ii|2[°o]?)\s+grado|scuol[ae]\s+superior[ei]|istitut[oi]\s+superior[ei])",
    re.I,
)

_A011_TEXT_RE = re.compile(r"discipline\s+letterarie\s+e\s+latino", re.I)
_A012_TEXT_RE = re.compile(r"discipline\s+letterarie", re.I)
_A012_EXCLUDE_RE = re.compile(
    r"latino|greco|primo\s+grado|\bi\s+grado\b|scuola\s+media|\ba[\-\.]?0?22\b|\ba[\-\.]?0?13\b",
    re.I,
)

# --- Geografia ---

TRAPANI_COMUNI: frozenset[str] = frozenset(
    {
        "trapani",
        "marsala",
        "mazara del vallo",
        "alcamo",
        "castelvetrano",
        "erice",
        "castellammare del golfo",
        "salemi",
        "partanna",
        "campobello di mazara",
        "valderice",
        "paceco",
        "custonaci",
        "pantelleria",
        "favignana",
        "gibellina",
        "calatafimi",
        "calatafimi segesta",
        "calatafimi-segesta",
        "petrosino",
        "san vito lo capo",
        "santa ninfa",
        "buseto palizzolo",
        "vita",
        "poggioreale",
        "salaparuta",
        "misiliscemi",
    }
)

TORINO_NON_CITY_COMUNI: frozenset[str] = frozenset(
    {
        "rivalta",
        "rivalta di torino",
        "moncalieri",
        "chieri",
        "rivoli",
        "collegno",
        "pinerolo",
        "ivrea",
        "settimo torinese",
        "grugliasco",
        "nichelino",
        "venaria",
        "venaria reale",
        "chivasso",
        "orbassano",
        "cirie",
        "carmagnola",
        "giaveno",
        "susa",
        "alpignano",
        "pianezza",
        "caselle torinese",
        "leinì",
        "leini",
        "san mauro torinese",
        "piossasco",
        "beinasco",
        "vinovo",
        "carignano",
        "trofarello",
        "santena",
        "avigliana",
        "bussoleno",
        "cuorgne",
        "rivarolo canavese",
        "caluso",
        "strambino",
        "pavone canavese",
        "candiolo",
        "none",
        "volpiano",
        "castellamonte",
        "san benigno canavese",
        "orbassano",
        "torre pellice",
        "luserna san giovanni",
        "mondovi",
        "cuneo",
        "asti",
        "alessandria",
        "novara",
        "biella",
        "vercelli",
    }
)

_PROV_SIGLA_RE = re.compile(r"\(\s*([A-Z]{2})\s*\)")

_TORINO_NON_CITY_RE = re.compile(
    r"\b(" + "|".join(re.escape(c) for c in sorted(TORINO_NON_CITY_COMUNI, key=len, reverse=True)) + r")\b",
    re.I,
)
_TRAPANI_COMUNI_RE = re.compile(
    r"\b(" + "|".join(re.escape(c) for c in sorted(TRAPANI_COMUNI, key=len, reverse=True)) + r")\b",
    re.I,
)

_MECC_TO_RE = re.compile(r"\bTO[A-Z]{2}[A-Z0-9]{6}\b", re.I)
_MECC_TP_RE = re.compile(r"\bTP[A-Z]{2}[A-Z0-9]{6}\b", re.I)

# --- Estrazione metadati ---

_DEADLINE_RE = re.compile(
    r"(?:scadenza|entro\s+(?:e\s+non\s+oltre\s+)?(?:le\s+ore|il\s+giorno|il)?|termine(?:\s+ultimo)?|presentazione\s+domande\s+entro)"
    r"[\s:,\-]*(?:il\s+|giorno\s+|le\s+ore\s+)?"
    r"([^\n.;]{4,60}?(?:\d{1,2}[/\.\-]\d{1,2}[/\.\-]\d{2,4}|\d{1,2}[:\.]\d{2}))",
    re.I,
)

_HOURS_RE = re.compile(
    r"(\b\d{1,2}\s*(?:ore|h)(?:\s*settimanali)?\b"
    r"|fino\s+al\s+\d{1,2}[/\.\-]\d{1,2}[/\.\-]\d{2,4}"
    r"|fino\s+al\s+termine\s+delle\s+(?:lezioni|attivit[àa]\s+didattiche)"
    r"|supplenza\s+(?:breve|annuale|fino\s+al\s+[^\n.,;]{3,35}))",
    re.I,
)

_APPLY_URL_RE = re.compile(
    r"https?://(?:"
    r"madinterpello\.portaleargo\.it[^\s\"'<>)]*"
    r"|forms\.gle/[^\s\"'<>)]+"
    r"|docs\.google\.com/forms/[^\s\"'<>)]+"
    r"|nuvola\.madisoft\.it/mad[^\s\"'<>)]*"
    r"|serviziweb\.axioscloud\.it[^\s\"'<>)]*mad[^\s\"'<>)]*"
    r"|[^\s\"'<>)]*argomad[^\s\"'<>)]*"
    r")",
    re.I,
)

_EMAIL_RE = re.compile(r"\b[a-z0-9._%+\-]+@(?:pec\.)?[a-z0-9.\-]+\.(?:it|eu|org|com)\b", re.I)


def strip_accents(text: str) -> str:
    """Rimuove gli accenti per confronti normalizzati."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_whitespace(text: str) -> str:
    """Collassa whitespace multipli."""
    return " ".join(text.split())


def is_interpello_candidate(title: str, text: str = "") -> bool:
    """Ritorna True se titolo/testo indicano un bando di interpello docenti (non atto post-selezione o ATA)."""
    title_norm = normalize_whitespace(title)
    combined = normalize_whitespace(f"{title} {text}")
    if not _POSITIVE_RE.search(combined):
        return False

    # Esclusione forte su ATA nel titolo (se non parla esplicitamente di docenti/classi)
    if _ATA_RE.search(title_norm) and "docent" not in title_norm.lower():
        return False

    # Esclusione forte su atti post-selezione nel titolo (es. individuazioni, contratti, graduatorie)
    title_for_post = normalize_whitespace(title_norm.replace("_", " "))
    if _POST_SELECTION_RE.search(title_for_post) and not _EXPLICIT_NOTICE_RE.search(title_for_post):
        return False

    return True


def normalize_cdc(code: str) -> str:
    """Normalizza una sigla classe di concorso (es. 'A-11' -> 'A011', 'ad-ee' -> 'ADEE')."""
    cleaned = re.sub(r"[\s\-\.]", "", code).upper()
    m = re.fullmatch(r"([AB])(\d{2})", cleaned)
    if m:
        return f"{m.group(1)}0{m.group(2)}"
    return cleaned


def extract_all_codes(text: str) -> list[str]:
    """Estrae tutte le sigle classe di concorso / posto riconosciute nel testo."""
    found: list[str] = []
    for raw in _ALL_CDC_RE.findall(text):
        norm = normalize_cdc(raw)
        if norm not in found:
            found.append(norm)
    return found


def extract_matching_classes(text: str, target_classes: Iterable[str]) -> list[str]:
    """Restituisce le classi target trovate nel testo (per codice o sinonimo testuale affidabile)."""
    targets = [normalize_cdc(c) for c in target_classes]
    norm_text = normalize_whitespace(text)
    matched: list[str] = []

    for code in targets:
        pat = _CODE_PATTERNS.get(code)
        if pat and pat.search(norm_text):
            matched.append(code)
            continue

        # Fallback testuali mirati
        if code == "EEEE" and _PRIMARIA_COMUNE_RE.search(norm_text):
            matched.append(code)
        elif code == "ADEE" and _PRIMARIA_SOSTEGNO_RE.search(norm_text):
            matched.append(code)
        elif code == "ADSS" and _SECONDARIA2_SOSTEGNO_RE.search(norm_text):
            matched.append(code)
        elif code == "A011" and _A011_TEXT_RE.search(norm_text):
            matched.append(code)
        elif code == "A012" and _A012_TEXT_RE.search(norm_text):
            if not _A011_TEXT_RE.search(norm_text) and not _A012_EXCLUDE_RE.search(norm_text):
                matched.append(code)

    return matched


def classify_ust_zone(
    ust_zone: str,
    text: str,
    known_school_codes: set[str] | None = None,
    known_school_names: list[str] | None = None,
) -> tuple[bool, str]:
    """
    Valuta se un avviso pubblicato su un UST appartiene effettivamente alla zona target.
    Gli UST ripubblicano spesso interpelli nazionali da altre province (es. Empoli (FI), Mondovì (CN)).
    Restituisce (accepted, detected_comune).
    """
    norm = normalize_whitespace(strip_accents(text))
    low = norm.lower()

    # Controlla sigle provincia esplicite tipo "(FI)", "(CN)", "(CA)"
    sigle = {s.upper() for s in _PROV_SIGLA_RE.findall(text)}

    if ust_zone == "torino_city":
        foreign_sigle = sigle - {"TO"}
        if foreign_sigle and "(TO)" not in text.upper():
            return False, ""

        # Se contiene codice meccanografico esplicito TO...
        mecc_matches = [m.upper() for m in _MECC_TO_RE.findall(norm)]
        if known_school_codes and mecc_matches:
            if any(m in known_school_codes for m in mecc_matches):
                return True, "TORINO"
            # Codice TO ma non di Torino città
            return False, ""

        # Controlla nomi scuole noti di Torino città
        if known_school_names:
            for sname in known_school_names:
                if len(sname) >= 6 and sname in low:
                    return True, "TORINO"

        # Escludi esplicitamente comuni della cintura / altre province piemontesi
        if _TORINO_NON_CITY_RE.search(low) and "torino" not in low:
            return False, ""
        if _TORINO_NON_CITY_RE.search(low) and "interpello nazionale" in low:
            return False, ""

        # Accetta se cita Torino città o istituto comprensivo/liceo di Torino senza altri comuni
        if re.search(r"\btorino\b", low) and not _TORINO_NON_CITY_RE.search(low):
            return True, "TORINO"

        # Se è un interpello nazionale senza menzione di Torino città, scarta
        if "nazionale" in low:
            return False, ""

        return False, ""

    if ust_zone == "grugliasco":
        foreign_sigle = sigle - {"TO"}
        if foreign_sigle and "(TO)" not in text.upper():
            return False, ""

        mecc_matches = [m.upper() for m in _MECC_TO_RE.findall(norm)]
        if known_school_codes and mecc_matches:
            if any(m in known_school_codes for m in mecc_matches):
                return True, "GRUGLIASCO"
            return False, ""

        if known_school_names:
            for sname in known_school_names:
                if len(sname) >= 6 and sname in low:
                    return True, "GRUGLIASCO"

        if re.search(r"\bgrugliasco\b", low):
            return True, "GRUGLIASCO"

        return False, ""

    if ust_zone == "trapani_prov":
        foreign_sigle = sigle - {"TP"}
        if foreign_sigle and "(TP)" not in text.upper():
            return False, ""

        mecc_matches = [m.upper() for m in _MECC_TP_RE.findall(norm)]
        if known_school_codes and any(m in known_school_codes for m in mecc_matches):
            return True, "TRAPANI"
        if mecc_matches:
            return True, "TRAPANI"

        m_com = _TRAPANI_COMUNI_RE.search(low)
        if m_com:
            return True, m_com.group(1).upper()

        if known_school_names:
            for sname in known_school_names:
                if len(sname) >= 6 and sname in low:
                    return True, "TRAPANI"

        if "nazionale" in low:
            return False, ""

        # Su UST Trapani gli avvisi locali senza sigla esterna sono della provincia, ma richiediamo almeno un indizio locale
        return False, ""

    return True, ""


def extract_metadata(text: str, page_links: list[str] | None = None) -> dict[str, str]:
    """Estrae scadenza, durata/ore e link o email per candidarsi."""
    norm = normalize_whitespace(text)
    deadline = ""
    m_dead = _DEADLINE_RE.search(norm)
    if m_dead:
        deadline = m_dead.group(1).strip(" .,:;-")

    hours_parts: list[str] = []
    for m_h in _HOURS_RE.finditer(norm):
        val = m_h.group(1).strip(" .,:;-")
        if val.lower() not in [p.lower() for p in hours_parts]:
            hours_parts.append(val)
        if len(hours_parts) >= 2:
            break
    hours_info = " · ".join(hours_parts)

    apply_url = ""
    # Prima cerca nei link espliciti della pagina
    for link in page_links or []:
        if _APPLY_URL_RE.match(link):
            apply_url = link
            break
    if not apply_url:
        m_url = _APPLY_URL_RE.search(text)
        if m_url:
            apply_url = m_url.group(0).rstrip(".,;)")
    if not apply_url:
        # Cerca eventuale mailto / PEC istituzionale nel testo se si parla di invio domanda
        if re.search(r"candidatur|domanda|inviare|istanza|pec", norm, re.I):
            m_mail = _EMAIL_RE.search(norm)
            if m_mail:
                apply_url = f"mailto:{m_mail.group(0)}"

    return {
        "deadline": deadline,
        "hours_info": hours_info,
        "apply_url": apply_url,
    }


def normalize_school_key(school_code: str, school_name: str, title: str = "") -> str:
    """Chiave canonica per identificare una scuola (silenzia o deduplica)."""
    if school_code:
        return school_code.strip().upper()
    base = strip_accents(school_name or title).lower()
    base = re.sub(r"\b(istituto|comprensivo|statale|direzione|didattica|scuola|liceo|i\.?c\.?|i\.?i\.?s\.?s?\.?|d\.?d\.?)\b", " ", base)
    tokens = re.findall(r"[a-z0-9]{3,}", base)
    return "_".join(tokens[:4]) or "unknown"


def compute_dedup_key(
    school_code: str,
    school_name: str,
    matched_classes: list[str],
    title: str = "",
) -> str:
    """Calcola la chiave di deduplica cross-source (es. Albo scuola vs UST)."""
    skey = normalize_school_key(school_code, school_name, title)
    cls_part = ",".join(sorted(set(matched_classes)))
    raw = f"{skey}|{cls_part}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


# --- Parsing date e scadenze italiane ---

_IT_MONTHS: dict[str, int] = {
    "gennaio": 1,
    "gen": 1,
    "febbraio": 2,
    "feb": 2,
    "marzo": 3,
    "mar": 3,
    "aprile": 4,
    "apr": 4,
    "maggio": 5,
    "mag": 5,
    "giugno": 6,
    "giu": 6,
    "luglio": 7,
    "lug": 7,
    "agosto": 8,
    "ago": 8,
    "settembre": 9,
    "set": 9,
    "sett": 9,
    "ottobre": 10,
    "ott": 10,
    "novembre": 11,
    "nov": 11,
    "dicembre": 12,
    "dic": 12,
}

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_DATE_RE = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b")
_IT_TEXT_DATE_RE = re.compile(
    r"\b(\d{1,2})\s+(gennaio|gen|febbraio|feb|marzo|mar|aprile|apr|maggio|mag|giugno|giu|"
    r"luglio|lug|agosto|ago|settembre|set|sett|ottobre|ott|novembre|nov|dicembre|dic)\b(?:\s+(\d{4}))?",
    re.I,
)
_TIME_HM_RE = re.compile(r"(?:alle|ore|h\.?)\s*(\d{1,2})(?:[:.](\d{2}))?\b|\b(\d{1,2})[:.](\d{2})\b", re.I)


def parse_date_iso(text: str, *, default_year: int | None = None) -> str:
    """Estrae una data in formato ISO YYYY-MM-DD da formati italiani, ISO o RFC-2822."""
    raw = (text or "").strip()
    if not raw:
        return ""

    m_iso = _ISO_DATE_RE.search(raw)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            pass

    m_dmy = _DMY_DATE_RE.search(raw)
    if m_dmy:
        d, mo, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if y < 100:
            y += 2000
        if 2000 <= y <= 2100:
            try:
                return date(y, mo, d).isoformat()
            except ValueError:
                pass

    m_it = _IT_TEXT_DATE_RE.search(strip_accents(raw))
    if m_it:
        d = int(m_it.group(1))
        mo = _IT_MONTHS.get(m_it.group(2).lower(), 0)
        y = int(m_it.group(3)) if m_it.group(3) else (default_year or datetime.now().year)
        if mo:
            try:
                return date(y, mo, d).isoformat()
            except ValueError:
                pass

    if "," in raw and any(m in raw for m in ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")):
        try:
            return parsedate_to_datetime(raw).date().isoformat()
        except Exception:
            pass

    return ""


def parse_deadline_iso(deadline_text: str, fallback_date_text: str = "") -> str:
    """Estrae data e ora di scadenza in formato YYYY-MM-DDTHH:MM (default 23:59 se manca l'ora)."""
    raw = (deadline_text or "").strip()
    if not raw:
        return ""

    fb_iso = parse_date_iso(fallback_date_text)
    fb_year = int(fb_iso[:4]) if fb_iso else None
    d_iso = parse_date_iso(raw, default_year=fb_year)
    if not d_iso and fb_iso:
        try:
            fb_date = date.fromisoformat(fb_iso)
            if "domani" in raw.lower():
                d_iso = (fb_date + timedelta(days=1)).isoformat()
            elif _TIME_HM_RE.search(raw):
                d_iso = fb_date.isoformat()
        except ValueError:
            pass

    if not d_iso:
        return ""

    hh, mm = 23, 59
    m_t = _TIME_HM_RE.search(raw)
    if m_t:
        if m_t.group(1) is not None:
            hh = int(m_t.group(1))
            mm = int(m_t.group(2) or 0)
        elif m_t.group(3) is not None:
            hh = int(m_t.group(3))
            mm = int(m_t.group(4) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            hh, mm = 23, 59

    return f"{d_iso}T{hh:02d}:{mm:02d}"


def is_notice_open(published_date: str, deadline_dt: str, now_local: datetime) -> bool:
    """Verifica se un avviso è ancora aperto rispetto all'orario locale corrente."""
    now_naive = now_local.replace(tzinfo=None)
    if deadline_dt:
        try:
            dl = datetime.strptime(deadline_dt[:16], "%Y-%m-%dT%H:%M")
            return dl >= now_naive
        except ValueError:
            pass

    if published_date:
        try:
            pub = date.fromisoformat(published_date[:10])
            age_days = (now_naive.date() - pub).days
            return -1 <= age_days <= 14
        except ValueError:
            pass

    return False
