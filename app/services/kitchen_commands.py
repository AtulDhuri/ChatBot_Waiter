"""Kitchen voice command interpreter (Phase 2: interpretation only).

Turns a transcript such as "Chicken Soup do ban gaye" into a structured
command (dish, quantity, portion, action) using the restaurant's own menu.

This module is deliberately pure: it receives menu rows that the caller has
already loaded, never opens a database session and never imports anything
that can write KOT, order or menu data. Interpreting a command cannot change
anything.

Pipeline: normalise -> match a menu dish -> classify the remaining words
(action / quantity / portion / filler) -> validate -> structured result.

Matching is deterministic and conservative:
  * only dishes from the given restaurant's menu are considered;
  * a word may differ from the menu spelling by one edit or by spelling
    variants that sound the same (chikan = chicken), and must start with
    the same sound;
  * a short name ("paneer") is accepted only if exactly one dish fits;
  * if two dishes fit equally well the result is AMBIGUOUS, never a guess.

An optional AI fallback (off by default, VOICE_AI_FALLBACK) may only choose
a dish from the same candidate list; quantity, portion and action always come
from the rules below.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger("waiter.voice.commands")

START_PREPARING = "START_PREPARING"
MARK_READY = "MARK_READY"
ACTIONS = (START_PREPARING, MARK_READY)
HALF, FULL = "HALF", "FULL"

VALID, AMBIGUOUS, INVALID, UNSUPPORTED = "VALID", "AMBIGUOUS", "INVALID", "UNSUPPORTED"

MESSAGES = {
    "EMPTY_TRANSCRIPT": "Nothing was heard. Please try again.",
    "TOO_LONG": "Please say one short command at a time.",
    "MULTIPLE_COMMANDS": "Please say one dish at a time.",
    "UNSUPPORTED_ACTION": "Only Start and Ready can be used by voice.",
    "ACTION_REQUIRED": "Please say Start or Ready.",
    "CONFLICTING_ACTIONS": "Please say either Start or Ready, not both.",
    "DISH_NOT_FOUND": "Could not identify the dish. Please try again.",
    "DISH_AMBIGUOUS": "More than one dish matches. Please say the full dish name.",
    "DISH_UNAVAILABLE": "This dish is marked unavailable on the menu.",
    "DISH_NOT_IN_DEPARTMENT": "This dish is not prepared in this section.",
    "QUANTITY_REQUIRED": "Please say the quantity.",
    "MULTIPLE_QUANTITIES": "Please say only one quantity.",
    "INVALID_QUANTITY": "Please say a whole number quantity.",
    "QUANTITY_TOO_LARGE": "Quantity looks too large. Please check and try again.",
    "PORTION_REQUIRED": "Please specify Half or Full.",
    "PORTION_NOT_AVAILABLE": "This portion is not on the menu for this dish.",
    "CONFLICTING_PORTIONS": "Please say either Half or Full.",
}

_LEXICON_PATH = os.path.join(os.path.dirname(__file__), "voice_lexicon.json")


# ── Text normalisation ─────────────────────────────────────────────────────

_DEV_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_DEV_CONS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh",
    "ज": "j", "झ": "jh", "ञ": "n", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh",
    "ण": "n", "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p",
    "फ": "ph", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l",
    "ळ": "l", "व": "v", "श": "sh", "ष": "sh", "स": "s", "ह": "h",
}
_DEV_PRECOMPOSED = {  # nukta letters that NFC keeps precomposed or not
    "क़": "k", "ख़": "kh", "ग़": "g", "ज़": "z", "ड़": "r", "ढ़": "rh", "फ़": "f", "य़": "y",
}
_DEV_NUKTA = {"j": "z", "ph": "f", "d": "r", "dh": "rh", "k": "k", "kh": "kh", "g": "g"}
_DEV_VOWELS = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo", "ए": "e",
    "ऐ": "ai", "ओ": "o", "औ": "au", "ऋ": "ri", "ऑ": "o", "ॲ": "e",
}
_DEV_MATRAS = {
    "ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "े": "e", "ै": "ai",
    "ो": "o", "ौ": "au", "ृ": "ri", "ॉ": "o", "ॅ": "e",
}
_VIRAMA, _NUKTA = "्", "़"


def transliterate_devanagari(text: str) -> str:
    """Rough Devanagari -> Latin (चिकन सूप तैयार -> chikan soop taiyaar).

    Only needs to be good enough for matching, not for display. Applies the
    Hindi/Marathi rule of dropping the final inherent 'a' (चिकन = chikan).
    """
    if not any("\u0900" <= ch <= "\u097f" for ch in text):
        return text
    out: List[str] = []
    pending = False        # last consonant still carries its inherent 'a'
    cons_in_word = 0
    for ch in text:
        if ch in _DEV_PRECOMPOSED or ch in _DEV_CONS:
            if pending:
                out.append("a")
            out.append(_DEV_PRECOMPOSED.get(ch) or _DEV_CONS[ch])
            pending = True
            cons_in_word += 1
        elif ch == _NUKTA:
            if out and out[-1] in _DEV_NUKTA:
                out[-1] = _DEV_NUKTA[out[-1]]
        elif ch in _DEV_MATRAS:
            out.append(_DEV_MATRAS[ch])
            pending = False
        elif ch == _VIRAMA:
            pending = False
        elif ch in ("ं", "ँ", "ः"):
            if pending:
                out.append("a")
                pending = False
            out.append("h" if ch == "ः" else "n")
        elif ch in _DEV_VOWELS:
            if pending:
                out.append("a")
                pending = False
            out.append(_DEV_VOWELS[ch])
        else:
            if pending and cons_in_word == 1:
                out.append("a")       # one-letter words keep their vowel (न = na)
            pending = False
            cons_in_word = 0
            out.append(" " if ch in "।॥" else ch)
    if pending and cons_in_word == 1:
        out.append("a")
    return "".join(out)


_BADNUM_RE = re.compile(r"\d+\s*[.,/]\s*\d+")
_SPLIT_RE = re.compile(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])")
_NONWORD_RE = re.compile(r"[^a-z0-9_]+")
BADNUM = "__badnum__"


def normalize(text: str) -> List[str]:
    """Lower-case Latin tokens; Devanagari transliterated; digits split off."""
    s = unicodedata.normalize("NFC", text or "").translate(_DEV_DIGITS)
    s = transliterate_devanagari(s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = _BADNUM_RE.sub(f" {BADNUM} ", s)
    s = s.replace("&", " and ").replace("'", "").replace("’", "")
    s = _SPLIT_RE.sub(" ", s)
    s = _NONWORD_RE.sub(" ", s)
    return s.split()


def light(word: str) -> str:
    """Fold long vowels and doubled letters: taiyaar -> taiyar, shuroo -> shuru."""
    w = word.replace("ee", "i").replace("oo", "u")
    return re.sub(r"(.)\1+", r"\1", w)


_PHON_SUBS = (
    ("tch", "C"), ("ch", "C"), ("sh", "s"), ("ck", "k"), ("kh", "k"), ("gh", "g"),
    ("th", "t"), ("dh", "d"), ("bh", "b"), ("ph", "f"), ("jh", "j"), ("q", "k"),
    ("x", "ks"), ("w", "v"), ("z", "j"), ("c", "k"), ("C", "c"),
)
_VOWEL_RUN = re.compile(r"[aeiou]+")


def phon(word: str) -> str:
    """Sound key for dish words: chicken/chikan -> cakan, paneer/panir -> panar."""
    if word.isdigit():
        return word
    w = word
    for a, b in _PHON_SUBS:
        w = w.replace(a, b)
    if len(w) > 1:
        w = w[0] + w[1:].replace("h", "")
    if w.endswith("y"):
        w = w[:-1] + "i"
    w = re.sub(r"([^aeiou])\1+", r"\1", w)
    return _VOWEL_RUN.sub("a", w)


def _edit_distance_le1(a: str, b: str) -> bool:
    """True if a and b differ by at most one edit (incl. one transposition)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        if len(diff) == 1:
            return True
        return (len(diff) == 2 and diff[1] == diff[0] + 1
                and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    if la > lb:
        a, b = b, a
    i = j = 0
    skipped = False
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


# ── Lexicon (configurable word lists) ──────────────────────────────────────

@dataclass
class Lexicon:
    phrases: Dict[Tuple[str, ...], Tuple[str, Optional[str]]]
    max_phrase: int
    quantities: Dict[str, int]
    single_kinds: Dict[str, str]
    aliases: Dict[str, Dict[str, List[str]]]
    max_quantity: int
    max_chars: int
    max_tokens: int
    version: int


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = out[k] + v
        else:
            out[k] = v
    return out


def _build_lexicon(raw: dict, version: int) -> Lexicon:
    phrases: Dict[Tuple[str, ...], Tuple[str, Optional[str]]] = {}

    def add(words: Iterable[str], kind: str, value: Optional[str] = None):
        for w in words:
            key = tuple(light(t) for t in normalize(w))
            if key:
                phrases[key] = (kind, value)

    # Later groups win on conflicts: actions are the most specific.
    add(raw.get("fillers", []), "filler")
    add(raw.get("connectors", []), "connector")
    for portion, words in (raw.get("portions") or {}).items():
        add(words, "portion", portion.upper())
    add(raw.get("negations", []), "negation")
    add(raw.get("unsupported_actions", []), "unsupported")
    for action, words in (raw.get("actions") or {}).items():
        if action in ACTIONS:
            add(words, "action", action)

    quantities: Dict[str, int] = {}
    for value, words in (raw.get("quantities") or {}).items():
        for w in words:
            for t in normalize(w):
                quantities[t] = int(value)

    single = {k[0]: kind for k, (kind, _) in phrases.items() if len(k) == 1}
    for q in quantities:
        single.setdefault(light(q), "quantity")

    aliases: Dict[str, Dict[str, List[str]]] = {}
    for rkey, conf in (raw.get("restaurants") or {}).items():
        amap = (conf or {}).get("aliases") or {}
        aliases[str(rkey).lower()] = {
            str(name).strip().lower(): [str(a) for a in (lst or [])] for name, lst in amap.items()
        }

    return Lexicon(
        phrases=phrases,
        max_phrase=max((len(k) for k in phrases), default=1),
        quantities=quantities,
        single_kinds=single,
        aliases=aliases,
        max_quantity=int(raw.get("max_quantity", 50)),
        max_chars=int(raw.get("max_transcript_chars", 160)),
        max_tokens=int(raw.get("max_tokens", 25)),
        version=version,
    )


_lex_lock = threading.Lock()
_lexicon: Optional[Lexicon] = None
_lex_version = 0


def load_lexicon(extra_path: Optional[str] = None) -> Lexicon:
    """(Re)load the default word lists, merged with an optional override file."""
    global _lexicon, _lex_version
    with open(_LEXICON_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    if extra_path is None:
        try:
            from app.config import settings
            extra_path = settings.voice_lexicon_path
        except Exception:
            extra_path = ""
    if extra_path:
        with open(extra_path, encoding="utf-8") as f:
            raw = _merge(raw, json.load(f))
    with _lex_lock:
        _lex_version += 1
        _lexicon = _build_lexicon(raw, _lex_version)
        _INDEX_CACHE.clear()
    return _lexicon


def get_lexicon() -> Lexicon:
    return _lexicon or load_lexicon()


# ── Menu index (built once per menu snapshot, per restaurant) ──────────────

@dataclass
class Tok:
    raw: str
    light: str
    phon: str
    lex: bool = False          # a known command word: must match dishes exactly


@dataclass
class MenuEntry:
    id: int
    name: str
    department: str
    available: bool
    portion: Optional[str]     # HALF / FULL when the menu name says so, else None


@dataclass
class DishGroup:
    """Menu items that share a base name, e.g. 'Paneer Tikka Half/Full'."""
    key: str
    display: str
    forms: List[Tuple[List[Tok], bool]] = field(default_factory=list)  # (tokens, is_alias)
    items: List[MenuEntry] = field(default_factory=list)


@dataclass
class MenuIndex:
    groups: List[DishGroup]
    built_ms: float


def _tok(word: str, lex: Lexicon) -> Tok:
    lw = light(word)
    return Tok(raw=word, light=lw, phon=phon(word),
               lex=(lw in lex.single_kinds or word in lex.quantities))


def _form(words: List[str], lex: Lexicon) -> List[Tok]:
    """Dish-name tokens to match; joining words like 'n', 'with', '&' are optional."""
    toks = [_tok(w, lex) for w in words]
    core = [t for t in toks if lex.single_kinds.get(t.light) not in ("filler", "connector")]
    return core or toks


_INDEX_CACHE: Dict[Any, Tuple[Any, int, MenuIndex]] = {}
_INDEX_CACHE_MAX = 500


def build_menu_index(menu_items: Sequence[Dict[str, Any]], restaurant_keys: Sequence[str],
                     lex: Lexicon) -> MenuIndex:
    t0 = time.perf_counter()
    portion_words = {k[0]: v for k, (kind, v) in lex.phrases.items()
                     if kind == "portion" and len(k) == 1}
    groups: Dict[str, DishGroup] = {}
    for row in menu_items:
        name = (row.get("name") or "").strip()
        if not name or row.get("id") is None:
            continue
        words = normalize(name)
        portion = None
        base: List[str] = []
        for w in words:
            p = portion_words.get(light(w))
            if p and portion is None:
                portion = p
            else:
                base.append(w)
        if not base:
            continue
        key = " ".join(base)
        g = groups.get(key)
        if g is None:
            display = name
            if portion is not None:
                kept = [w for w in name.split()
                        if not any(portion_words.get(light(t)) for t in normalize(w))]
                display = " ".join(kept).strip(" -()") or name
            g = groups[key] = DishGroup(key=key, display=display)
            g.forms.append((_form(base, lex), False))
        g.items.append(MenuEntry(
            id=int(row["id"]), name=name,
            department=str(row.get("department") or "").strip(),
            available=bool(row.get("available", True)), portion=portion,
        ))

    # Restaurant aliases: extra spoken forms for an existing menu name.
    by_name = {}
    for g in groups.values():
        for it in g.items:
            by_name[it.name.lower()] = g
    for rk in restaurant_keys:
        for menu_name, alist in lex.aliases.get(str(rk).lower(), {}).items():
            g = by_name.get(menu_name)
            if g is None:
                continue          # alias for a dish this restaurant doesn't have
            for alias in alist:
                toks = _form(normalize(alias), lex)
                if toks:
                    g.forms.append((toks, True))
    return MenuIndex(groups=list(groups.values()),
                     built_ms=(time.perf_counter() - t0) * 1000)


def _get_index(restaurant: "RestaurantContext", lex: Lexicon) -> MenuIndex:
    """Reuse the index while the caller passes the same cached menu list.

    repo.get_menu_items returns the same list object until its 60 s cache
    expires or a menu edit invalidates it, so a new list means a new menu.
    """
    key = restaurant.id
    hit = _INDEX_CACHE.get(key)
    if hit and hit[0] is restaurant.menu_items and hit[1] == lex.version:
        return hit[2]
    idx = build_menu_index(restaurant.menu_items, restaurant.keys(), lex)
    if len(_INDEX_CACHE) >= _INDEX_CACHE_MAX:
        _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)))
    _INDEX_CACHE[key] = (restaurant.menu_items, lex.version, idx)
    return idx


# ── Matching ───────────────────────────────────────────────────────────────

def _tok_score(t: Tok, d: Tok) -> float:
    if t.raw == d.raw:
        return 1.0
    if t.raw.isdigit() or d.raw.isdigit() or t.lex or d.lex:
        return 0.0
    if min(len(t.raw), len(d.raw)) <= 3:
        return 0.95 if t.light == d.light else 0.0
    if t.phon == d.phon:
        return 0.92
    if t.phon[:1] != d.phon[:1]:
        return 0.0              # different first sound: tomato is not potato
    if _edit_distance_le1(t.raw, d.raw):
        return 0.85
    # Sound keys are lossy, so one edit there is only allowed on longer words
    # (tamatar ~ tomato); short keys like pizza/pulao would collide.
    if min(len(t.phon), len(d.phon)) >= 5 and _edit_distance_le1(t.phon, d.phon):
        return 0.8
    return 0.0


FUZZY = 0.92   # scores below this are spelling guesses, not exact/same-sound matches


@dataclass
class Match:
    group: DishGroup
    positions: List[int]
    matched: int
    total: int
    score: float
    alias: bool
    min_score: float = 1.0
    shortest: int = 99          # length of the shortest dish word in the matched form

    @property
    def full(self) -> bool:
        return self.matched == self.total

    @property
    def span(self) -> Tuple[int, int]:
        return self.positions[0], self.positions[-1]


def _match_group(toks: List[Tok], transparent: List[bool], g: DishGroup) -> Optional[Match]:
    best: Optional[Match] = None
    for form, is_alias in g.forms:
        n = len(form)
        for i in range(len(toks)):
            if transparent[i]:
                continue
            k, j = 0, i
            pos: List[int] = []
            score = 0.0
            low = 1.0
            while j < len(toks) and k < n:
                hit = None
                for kk in range(k, n):
                    s = _tok_score(toks[j], form[kk])
                    if s:
                        hit = (kk, s)
                        break
                if hit:
                    pos.append(j)
                    score += hit[1]
                    low = min(low, hit[1])
                    k = hit[0] + 1
                    j += 1
                elif transparent[j]:
                    j += 1
                else:
                    break
            if not pos:
                continue
            m = Match(g, pos, len(pos), n, score / len(pos), is_alias, low,
                      min(len(t.raw) for t in form))
            if best is None or (m.full, m.matched, m.score) > (best.full, best.matched, best.score):
                best = m
    return best


def _classify(toks: List[Tok], used: set, lex: Lexicon) -> Dict[str, Any]:
    """Label words outside the dish name: actions, quantities, portions, etc.

    Multi-word phrases win over single words ("chalu kar do" is one START
    phrase, so its "do" is not read as the quantity two).
    """
    out: Dict[str, Any] = {"actions": [], "portions": [], "qty": [], "unknown": [],
                           "bad_qty": False, "unsupported": False, "negation": False,
                           "connector": False}
    i, n = 0, len(toks)
    while i < n:
        if i in used:
            i += 1
            continue
        hit = None
        for L in range(min(lex.max_phrase, n - i), 0, -1):
            span = range(i, i + L)
            if any(p in used for p in span):
                continue
            key = tuple(toks[p].light for p in span)
            if key in lex.phrases:
                hit = (L, lex.phrases[key])
                break
        if hit:
            L, (kind, value) = hit
            if kind == "action":
                out["actions"].append(value)
            elif kind == "portion":
                out["portions"].append(value)
            elif kind in ("unsupported", "negation", "connector"):
                out[kind] = True
            i += L
            continue
        raw = toks[i].raw
        if raw == BADNUM:
            out["bad_qty"] = True
        elif raw.isdigit():
            out["qty"].append(int(raw))
        elif raw in lex.quantities:
            out["qty"].append(lex.quantities[raw])
        else:
            out["unknown"].append(i)
        i += 1
    return out


def _overlaps(a: Match, b: Match) -> bool:
    return not (a.span[1] < b.span[0] or b.span[1] < a.span[0])


# ── Public interface ───────────────────────────────────────────────────────

@dataclass
class RestaurantContext:
    id: int
    menu_items: Sequence[Dict[str, Any]]     # rows from repo.get_menu_items
    slug: Optional[str] = None

    def keys(self) -> List[str]:
        return [k for k in (self.slug, str(self.id)) if k]


def _result(status: str, reason: Optional[str], **fields) -> Dict[str, Any]:
    out = {
        "status": status,
        "reason": reason,
        "message": MESSAGES.get(reason, "") if reason else "",
        "dishId": None, "dishName": None, "quantity": None, "portion": None,
        "action": None, "department": None, "matchType": None,
        "source": "rules", "candidates": [],
    }
    out.update(fields)
    return out


def _dept_ok(entry: MenuEntry, department: Optional[str]) -> bool:
    return not department or entry.department.casefold() == department.casefold()


def interpret_kitchen_command(
    transcript: str,
    restaurant: RestaurantContext,
    department: Optional[str] = None,
    *,
    _force_item_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Interpret one spoken kitchen command. Pure function; never writes data."""
    t0 = time.perf_counter()
    res = _interpret(transcript, restaurant, (department or "").strip() or None, _force_item_id)
    res["interpretMs"] = round((time.perf_counter() - t0) * 1000, 2)
    return res


def _interpret(transcript: str, restaurant: RestaurantContext, department: Optional[str],
               force_item_id: Optional[int]) -> Dict[str, Any]:
    lex = get_lexicon()
    text = (transcript or "").strip()
    if not text:
        return _result(INVALID, "EMPTY_TRANSCRIPT")
    if len(text) > lex.max_chars:
        return _result(UNSUPPORTED, "TOO_LONG")
    words = normalize(text)
    if not words:
        return _result(INVALID, "EMPTY_TRANSCRIPT")
    if len(words) > lex.max_tokens:
        return _result(UNSUPPORTED, "TOO_LONG")

    toks = [_tok(w, lex) for w in words]
    transparent = [lex.single_kinds.get(t.light) in ("filler", "connector") for t in toks]
    index = _get_index(restaurant, lex)

    # 1. Dish candidates over the whole sentence.
    matches: List[Match] = []
    if force_item_id is None:
        for g in index.groups:
            m = _match_group(toks, transparent, g)
            if m:
                matches.append(m)

    def usable(g: DishGroup) -> List[MenuEntry]:
        return [e for e in g.items if e.available and _dept_ok(e, department)]

    chosen: Optional[Match] = None
    dish_error: Optional[Tuple[str, str, List[str]]] = None
    second_dish = False
    forced_group: Optional[DishGroup] = None

    if force_item_id is not None:
        for g in index.groups:
            if any(e.id == force_item_id for e in usable(g)):
                forced_group = g
                break
        if forced_group is None:
            dish_error = (INVALID, "DISH_NOT_FOUND", [])
    else:
        # Short one-word dish names (Sheera, Poha, Idli) must be said exactly
        # or sound the same; a spelling slip there is too likely to be a
        # different word. Longer ones (Lollypop, Biryani) may be corrected.
        matches = [m for m in matches
                   if not (m.full and m.total == 1 and m.min_score < FUZZY and m.shortest < 7)]
        primary = [m for m in matches if usable(m.group)]
        fulls = sorted((m for m in primary if m.full),
                       key=lambda m: (m.matched, m.score), reverse=True)
        if fulls:
            top = fulls[0]
            ties = [m for m in fulls[1:]
                    if (m.matched, round(m.score, 3)) == (top.matched, round(top.score, 3))
                    and _overlaps(m, top)]
            if ties:
                dish_error = (AMBIGUOUS, "DISH_AMBIGUOUS",
                              [top.group.display] + [m.group.display for m in ties][:2])
            else:
                chosen = top
            second_dish = any(not _overlaps(m, top) for m in fulls[1:])
        else:
            # Short names ("paneer"): every near-match counts as a rival, so
            # "soup" is ambiguous on a menu with "Tomato Soup" and "Chicken Souo".
            # A candidate must account for every word that isn't a command
            # word; otherwise "potato soup" would offer "Tomato"/"Aloo" dishes.
            content = set(_classify(toks, set(), lex)["unknown"])
            primary = [m for m in primary
                       if content <= set(m.positions) and m.min_score >= 0.85]
            most = max((m.matched for m in primary), default=0)
            tops = [m for m in primary if m.matched == most]
            if len(tops) > 1:
                dish_error = (AMBIGUOUS, "DISH_AMBIGUOUS",
                              sorted(m.group.display for m in tops)[:3])
            elif tops and tops[0].score >= 0.92:
                chosen = tops[0]
            else:
                # Explain why nothing usable matched.
                other_full = [m for m in matches if m.full]
                if any(any(e.available for e in m.group.items) for m in other_full) and department:
                    dish_error = (INVALID, "DISH_NOT_IN_DEPARTMENT", [])
                elif other_full:
                    dish_error = (INVALID, "DISH_UNAVAILABLE", [])
                else:
                    dish_error = (INVALID, "DISH_NOT_FOUND", [])

    used = set(chosen.positions) if chosen else set()

    # 2. Classify the words that are not part of the dish name.
    w = _classify(toks, used, lex)
    actions, portions, qty_values, unknown = w["actions"], w["portions"], w["qty"], w["unknown"]
    bad_qty, unsupported, negation, connector = w["bad_qty"], w["unsupported"], w["negation"], w["connector"]

    # A partial name ("paneer") is only trusted when nothing else was said
    # that could be the rest of a different dish name.
    # Same for a spelling-corrected full name ("chicken shoup"): accept it
    # only when every other word in the sentence is accounted for.
    if chosen is not None and unknown and (not chosen.full or chosen.min_score < FUZZY):
        chosen = None
        dish_error = (INVALID, "DISH_NOT_FOUND", [])

    # Partially understood fields are returned for display/debugging even
    # when the command is not valid; dishId is only set once fully resolved.
    action = actions[0] if len(set(actions)) == 1 else None
    quantity = qty_values[0] if len(set(qty_values)) == 1 else None
    group = chosen.group if chosen else forced_group
    partial = dict(dishName=group.display if group else None, quantity=quantity,
                   action=action, department=department)

    # 3. Validate, most fundamental problems first.
    if unsupported or negation:
        return _result(UNSUPPORTED, "UNSUPPORTED_ACTION", **partial)
    if second_dish:
        return _result(UNSUPPORTED, "MULTIPLE_COMMANDS", **partial)
    if connector and (len(set(qty_values)) > 1 or len(actions) > 1 or unknown):
        return _result(UNSUPPORTED, "MULTIPLE_COMMANDS", **partial)
    if dish_error:
        status, reason, cands = dish_error
        return _result(status, reason, candidates=cands, **partial)
    if bad_qty:
        return _result(INVALID, "INVALID_QUANTITY", **partial)
    if not qty_values:
        return _result(AMBIGUOUS, "QUANTITY_REQUIRED", **partial)
    if len(set(qty_values)) > 1:
        return _result(AMBIGUOUS, "MULTIPLE_QUANTITIES", **partial)
    if quantity <= 0:
        return _result(INVALID, "INVALID_QUANTITY", **partial)
    if quantity > lex.max_quantity:
        return _result(INVALID, "QUANTITY_TOO_LARGE", **partial)
    if not actions:
        return _result(INVALID, "ACTION_REQUIRED", **partial)
    if len(set(actions)) > 1:
        return _result(AMBIGUOUS, "CONFLICTING_ACTIONS", **partial)

    # 4. Portion: resolve the exact menu item.
    items = usable(group)
    spoken = set(portions)
    if len(spoken) > 1:
        return _result(AMBIGUOUS, "CONFLICTING_PORTIONS", **partial)
    entry: Optional[MenuEntry] = None
    if not spoken:
        if len(items) == 1:
            entry = items[0]
        elif all(e.portion is None for e in items):
            return _result(AMBIGUOUS, "DISH_AMBIGUOUS", **partial)   # duplicate menu names
        else:
            return _result(AMBIGUOUS, "PORTION_REQUIRED", **partial)
    else:
        want = next(iter(spoken))
        exact = [e for e in items if e.portion == want]
        unlabeled = [e for e in items if e.portion is None]
        if len(exact) == 1:
            entry = exact[0]
        elif len(exact) > 1:
            return _result(AMBIGUOUS, "DISH_AMBIGUOUS", **partial)
        elif want == FULL and len(unlabeled) == 1:
            entry = unlabeled[0]      # the dish's only non-half portion, as on the menu
        else:
            return _result(INVALID, "PORTION_NOT_AVAILABLE", **partial)

    if chosen is None:
        match_type = "ai"
    elif not chosen.full:
        match_type = "partial"
    elif chosen.alias:
        match_type = "alias"
    elif chosen.score >= 0.999:
        match_type = "exact"
    else:
        match_type = "fuzzy"
    return _result(
        VALID, None,
        dishId=entry.id, dishName=entry.name, quantity=quantity,
        portion=entry.portion, action=action, department=entry.department,
        matchType=match_type,
    )


# ── Optional AI fallback (disabled unless VOICE_AI_FALLBACK=true) ──────────

_AI_REASONS = {"DISH_NOT_FOUND", "DISH_AMBIGUOUS"}
_AI_MAX_CHARS = 120
_AI_MAX_CANDIDATES = 200


async def interpret_kitchen_command_async(
    transcript: str,
    restaurant: RestaurantContext,
    department: Optional[str] = None,
    *,
    ai_enabled: Optional[bool] = None,
) -> Dict[str, Any]:
    """Rules first; optionally ask the AI to pick the dish when only the dish failed.

    The AI sees the transcript and this restaurant's available dishes (id +
    name) and may answer with one of those ids or null. Everything else
    (quantity, portion, action) still comes from the rules, and the AI's
    answer is re-validated by the same rules. The result is never executed.
    """
    res = interpret_kitchen_command(transcript, restaurant, department)
    if ai_enabled is None:
        from app.config import settings
        ai_enabled = settings.voice_ai_fallback
    if (not ai_enabled or res["status"] == VALID or res["reason"] not in _AI_REASONS
            or len(transcript or "") > _AI_MAX_CHARS
            or res["quantity"] is None or res["action"] is None):
        return res

    t0 = time.perf_counter()
    lex = get_lexicon()
    dept = (department or "").strip() or None
    index = _get_index(restaurant, lex)
    cands = [{"id": e.id, "name": e.name}
             for g in index.groups for e in g.items
             if e.available and _dept_ok(e, dept)][:_AI_MAX_CANDIDATES]
    allowed = {c["id"] for c in cands}
    try:
        dish_id = await _ai_pick_dish(transcript, cands)
    except Exception as exc:   # AI is an optional helper; never fail the request
        logger.warning("Voice AI fallback failed: %s", type(exc).__name__)
        dish_id = None
    ai_ms = round((time.perf_counter() - t0) * 1000, 1)
    if dish_id is None or dish_id not in allowed:
        res["aiMs"] = ai_ms
        return res
    forced = interpret_kitchen_command(transcript, restaurant, department, _force_item_id=dish_id)
    forced["source"] = "ai"
    forced["aiMs"] = ai_ms
    forced["interpretMs"] = round(res["interpretMs"] + forced["interpretMs"], 2)
    # Rules must still agree on everything except the dish words.
    if forced["status"] != VALID:
        return res | {"aiMs": ai_ms}
    return forced


async def _ai_pick_dish(transcript: str, candidates: List[Dict[str, Any]]) -> Optional[int]:
    from app.config import settings
    from app.services.llm import _get_client

    client = _get_client()
    if client is None or not candidates:
        return None
    menu = "\n".join(f'{c["id"]}: {c["name"]}' for c in candidates)
    resp = await client.with_options(max_retries=0, timeout=4.0).chat.completions.create(
        model=settings.chat_model,
        temperature=0,
        messages=[
            {"role": "system", "content": (
                "You map a cook's spoken kitchen command (English, Hindi or Marathi, "
                "possibly misheard by speech recognition) to ONE dish from the menu list. "
                "Answer with the id of the dish the cook clearly meant. If no dish clearly "
                "fits, or more than one could fit, answer null. Never invent an id.")},
            {"role": "user", "content": f"Menu (id: name):\n{menu}\n\nCommand: {transcript}"},
        ],
        response_format={"type": "json_schema", "json_schema": {
            "name": "dish_choice", "strict": True,
            "schema": {"type": "object", "additionalProperties": False,
                       "properties": {"dish_id": {"type": ["integer", "null"]}},
                       "required": ["dish_id"]},
        }},
    )
    data = json.loads(resp.choices[0].message.content or "{}")
    val = data.get("dish_id")
    return int(val) if isinstance(val, int) else None
