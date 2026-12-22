"""Toponym normalization and alias expansion for Ukrainian, Russian, and English names."""

from __future__ import annotations

import re
from collections.abc import Callable

_APOSTROPHE_RE = re.compile(r"[’ʼ`´ʹ′]")
_DASH_RE = re.compile(r"[–—−]")
# Leading settlement/water type words and common abbreviations.
_PREFIX_RE = re.compile(
    r"^(?:"
    r"м\.?|місто|"
    r"смт\.?|с-ще\.?|селище(?:\s+міського\s+типу)?|"
    r"с\.?|село|"
    r"н\.?\s*п\.?|"
    r"ст\.?\s*м\.?|станція\s+метро|метро|"
    r"р\.|річка|оз\.|озеро|"
    r"г\.|город|пос\.|поселок|посёлок|дер\.|деревня"
    r")\s+",
    re.IGNORECASE,
)
_QUOTES_RE = re.compile(r'[«»"„“”]')
_WS_RE = re.compile(r"\s+")

# Maps official КАТОТТГ oblast names to colloquial, historical, and foreign variants.
OBLAST_ALIASES: dict[str, list[str]] = {
    "Автономна Республіка Крим": [
        "АР Крим",
        "Крим",
        "Кримський півострів",
        "Республіка Крим",
        "Крым",
        "АР Крым",
        "Crimea",
    ],
    "Вінницька область": [
        "Вінницька",
        "Вінниччина",
        "Вінничина",
        "Винницкая область",
        "Vinnytsia Oblast",
    ],
    "Волинська область": ["Волинська", "Волинь", "Волынская область", "Volyn Oblast"],
    "Дніпропетровська область": [
        "Дніпропетровська",
        "Дніпропетровщина",
        "Дніпровщина",
        "Січеславщина",
        "Днепропетровская область",
        "Dnipropetrovsk Oblast",
    ],
    "Донецька область": ["Донецька", "Донеччина", "Донбас", "Донецкая область", "Donetsk Oblast"],
    "Житомирська область": ["Житомирська", "Житомирщина", "Житомирская область", "Zhytomyr Oblast"],
    "Закарпатська область": [
        "Закарпатська",
        "Закарпаття",
        "Закарпатская область",
        "Zakarpattia Oblast",
    ],
    "Запорізька область": [
        "Запорізька",
        "Запоріжчина",
        "Запоріжжя область",
        "Запорожская область",
        "Zaporizhzhia Oblast",
    ],
    "Івано-Франківська область": [
        "Івано-Франківська",
        "Івано-Франківщина",
        "Франківщина",
        "Прикарпаття",
        "Ивано-Франковская область",
        "Ivano-Frankivsk Oblast",
    ],
    "Київська область": ["Київська", "Київщина", "Киевская область", "Kyiv Oblast"],
    "Кіровоградська область": [
        "Кіровоградська",
        "Кіровоградщина",
        "Кропивниччина",
        "Кировоградская область",
        "Kirovohrad Oblast",
    ],
    "Луганська область": ["Луганська", "Луганщина", "Луганская область", "Luhansk Oblast"],
    "Львівська область": ["Львівська", "Львівщина", "Львовская область", "Lviv Oblast"],
    "Миколаївська область": [
        "Миколаївська",
        "Миколаївщина",
        "Николаевская область",
        "Mykolaiv Oblast",
    ],
    "Одеська область": ["Одеська", "Одещина", "Одесская область", "Odesa Oblast"],
    "Полтавська область": ["Полтавська", "Полтавщина", "Полтавская область", "Poltava Oblast"],
    "Рівненська область": ["Рівненська", "Рівненщина", "Ровенская область", "Rivne Oblast"],
    "Сумська область": ["Сумська", "Сумщина", "Сумская область", "Sumy Oblast"],
    "Тернопільська область": [
        "Тернопільська",
        "Тернопільщина",
        "Тернопольская область",
        "Ternopil Oblast",
    ],
    "Харківська область": ["Харківська", "Харківщина", "Харьковская область", "Kharkiv Oblast"],
    "Херсонська область": ["Херсонська", "Херсонщина", "Херсонская область", "Kherson Oblast"],
    "Хмельницька область": [
        "Хмельницька",
        "Хмельниччина",
        "Хмельницкая область",
        "Khmelnytskyi Oblast",
    ],
    "Черкаська область": ["Черкаська", "Черкащина", "Черкасская область", "Cherkasy Oblast"],
    "Чернівецька область": [
        "Чернівецька",
        "Чернівеччина",
        "Буковина",
        "Черновицкая область",
        "Chernivtsi Oblast",
    ],
    "Чернігівська область": [
        "Чернігівська",
        "Чернігівщина",
        "Черниговская область",
        "Chernihiv Oblast",
    ],
}

_HROMADA_SUFFIX_RE = re.compile(
    r"\s+(?:міська|селищна|сільська)?\s*(?:територіальна\s+)?(?:громада|отг|тг)$",
    re.IGNORECASE,
)
_RAION_SUFFIX_RE = re.compile(r"\s+(?:район|р-н|рн)$", re.IGNORECASE)
_OBLAST_SUFFIX_RE = re.compile(r"\s+(?:область|обл\.?)$", re.IGNORECASE)

_STREET_TYPE_WORDS = (
    r"вул\.?|вулиця|ул\.?|улица|"
    r"просп\.?|пр-т\.?|пр\.|проспект|"
    r"бул\.?|бульв\.?|бульвар|"
    r"пров\.?|провулок|пер\.?|переулок|"
    r"пл\.?|площа|площадь|майдан|"
    r"наб\.?|набережна|набережная|"
    r"шосе|шоссе|узвіз|спуск|алея|аллея|"
    r"проїзд|проезд|тупик|тракт"
)
_STREET_LEADING_RE = re.compile(rf"^(?:{_STREET_TYPE_WORDS})\s+", re.IGNORECASE)
_STREET_TRAILING_RE = re.compile(rf"\s+(?:{_STREET_TYPE_WORDS})$", re.IGNORECASE)


def normalize_name(text: str, *, strip_prefix: bool = True) -> str:
    """Turn a Ukrainian/Russian/English place name into a lowercase matching key."""
    s = text.strip()
    if not s:
        return ""
    s = _QUOTES_RE.sub("", s)
    s = _APOSTROPHE_RE.sub("'", s)
    s = _DASH_RE.sub("-", s)
    s = _WS_RE.sub(" ", s).strip(" ,.;:!?")
    if strip_prefix:
        # Loop because prefixes sometimes stack (like "с-ще м. ...").
        prev = None
        while prev != s:
            prev = s
            s = _PREFIX_RE.sub("", s).strip()
    s = _WS_RE.sub(" ", s).lower()
    s = s.replace("ё", "е")
    return s


def strip_admin_suffix(norm: str, level: str | None = None) -> str:
    """Drop a trailing admin suffix like область, район, or громада."""
    if not norm:
        return ""
    if level == "hromada" or level is None:
        stripped = _HROMADA_SUFFIX_RE.sub("", norm).strip()
        if stripped != norm:
            return stripped
    if level in ("raion", "city_district") or level is None:
        stripped = _RAION_SUFFIX_RE.sub("", norm).strip()
        if stripped != norm:
            return stripped
    if level == "oblast" or level is None:
        stripped = _OBLAST_SUFFIX_RE.sub("", norm).strip()
        if stripped != norm:
            return stripped
    return norm


def strip_street_type(norm: str) -> str:
    """Drop a leading or trailing street type word (вулиця, проспект, etc.)."""
    if not norm:
        return ""
    s = _STREET_LEADING_RE.sub("", norm).strip()
    s = _STREET_TRAILING_RE.sub("", s).strip()
    return s if len(s) >= 2 else norm


def _with_orthography_variants(norm: str) -> set[str]:
    """Return ``norm`` along with apostrophe-free and space-instead-of-hyphen versions."""
    out = {norm}
    if "'" in norm:
        out.add(norm.replace("'", ""))
    if "-" in norm:
        out.add(norm.replace("-", " "))
    return {x for x in out if x}


def canonical_forms(
    name: str,
    level: str,
    alt_names: list[str] | None = None,
) -> list[str]:
    """Build a sorted, deduplicated list of lookup keys for a gazetteer row."""
    raw_names = [name, *(alt_names or [])]
    if level == "oblast" and name in OBLAST_ALIASES:
        raw_names.extend(OBLAST_ALIASES[name])

    forms: set[str] = set()
    for raw in raw_names:
        norm = normalize_name(raw)
        if not norm:
            continue
        forms.update(_with_orthography_variants(norm))
        # Keep the unstripped version too for landmarks like "станція метро Лісова".
        raw_norm = normalize_name(raw, strip_prefix=False)
        if raw_norm and raw_norm != norm:
            forms.update(_with_orthography_variants(raw_norm))

        base = strip_admin_suffix(norm, level)
        if base and base != norm:
            forms.update(_with_orthography_variants(base))
        elif base:
            # Some КАТОТТГ entries only have the bare adjective, so add the suffixed form too.
            if level in ("raion", "city_district"):
                forms.update(_with_orthography_variants(f"{base} район"))
            elif level == "oblast" and not base.startswith("автономна"):
                forms.update(_with_orthography_variants(f"{base} область"))

        if level == "hromada" and base:
            forms.update(_with_orthography_variants(f"{base} громада"))
            forms.update(_with_orthography_variants(f"{base} територіальна громада"))

        if level == "street":
            street_base = strip_street_type(raw_norm or norm)
            if street_base and street_base != norm:
                forms.update(_with_orthography_variants(street_base))

    return sorted(forms)


def _add_variants(add: Callable[[str], None], s: str) -> None:
    if "'" in s:
        add(s.replace("'", ""))
    if "-" in s:
        add(s.replace("-", " "))


def query_forms(name: str, kind: str | None = None) -> list[str]:
    """Generate ordered normalized lookup variants for an extracted place name."""
    seen: list[str] = []

    def add(v: str) -> None:
        if v and v not in seen:
            seen.append(v)

    norm = normalize_name(name)
    raw_norm = normalize_name(name, strip_prefix=False)
    add(norm)
    if raw_norm != norm:
        add(raw_norm)
    _add_variants(add, norm)

    if kind == "street":
        street_base = strip_street_type(raw_norm or norm)
        if street_base and street_base != norm:
            add(street_base)
            _add_variants(add, street_base)

    stripped = strip_admin_suffix(norm, kind)
    if stripped != norm:
        add(stripped)
        if kind == "hromada":
            add(f"{stripped} громада")
        elif kind in ("raion", "city_district"):
            add(f"{stripped} район")
        elif kind == "oblast":
            add(f"{stripped} область")

    return seen
