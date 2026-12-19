# text_tokenizer.py — Pure Python port of Lua tokenizer text_utils.lua
import re

CYRILLIC_UPPER = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯÄÖÜẞ"
CYRILLIC_LOWER = "абвгдеёжзийклмнопрстуфхцчшщъыьэюяäöüß"

CYRILLIC_MAP = {CYRILLIC_UPPER[i]: CYRILLIC_LOWER[i] for i in range(len(CYRILLIC_UPPER))}
WORD_CHARS = set(CYRILLIC_UPPER + CYRILLIC_LOWER)
APOSTROPHE_CHARS = {"'", "’", "‘", "`", "´", "ʼ"}
UPPER_CHAR_CLASS = "A-Z" + CYRILLIC_UPPER
LOWER_CHAR_CLASS = "a-z" + CYRILLIC_LOWER
APOSTROPHE_CHAR_CLASS = "'’‘`´ʼ"
_ACRONYM_RE = re.compile(
    rf"^(?=[0-9]*[{UPPER_CHAR_CLASS}])[{UPPER_CHAR_CLASS}0-9]{{2,}}(?:[{APOSTROPHE_CHAR_CLASS}]s|s)?$"
)
_CAMEL_CASE_RE = re.compile(
    rf"[{UPPER_CHAR_CLASS}0-9]+(?=[{UPPER_CHAR_CLASS}][{LOWER_CHAR_CLASS}])"
    rf"|[{UPPER_CHAR_CLASS}]?[{LOWER_CHAR_CLASS}{APOSTROPHE_CHAR_CLASS}]+[0-9]*"
    rf"|[{UPPER_CHAR_CLASS}0-9]+"
)
INVISIBLE_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]+")


def strip_invisible_chars(text: str) -> str:
    """Strip zero-width and BOM invisible characters cleanly before tokenization."""
    if not text:
        return ""
    return INVISIBLE_CHARS_RE.sub("", text)


def utf8_to_lower(s: str) -> str:
    """Lowercase string mapping custom Cyrillic and German umlauts."""
    return "".join(CYRILLIC_MAP.get(c, c.lower()) for c in s)


def is_word_char(c: str) -> bool:
    """Check if character is a base word character (ASCII alnum or Russian/German mapping)."""
    if not c:
        return False
    if len(c) == 1:
        if ('a' <= c <= 'z') or ('A' <= c <= 'Z') or ('0' <= c <= '9'):
            return True
    return c in WORD_CHARS


# Informal apostrophe-less contractions recognized by spaCy
INFORMAL_CONTRACTIONS = {
    # Pronoun / Noun + 've
    "ive": 1,
    "youve": 3,
    "weve": 2,
    "theyve": 4,
    "couldve": 5,
    "shouldve": 6,
    "wouldve": 5,
    "mightve": 5,
    "mustve": 4,
    # Pronoun + 're (note: 'were' is omitted as it is past tense of 'be')
    "youre": 3,
    "theyre": 4,
    # Verb + n't (negation)
    "dont": 2,
    "didnt": 3,
    "doesnt": 4,
    "cant": 2,
    "wont": 2,
    "isnt": 2,
    "arent": 3,
    "wasnt": 3,
    "werent": 4,
    "hasnt": 3,
    "havent": 4,
    "hadnt": 3,
    "couldnt": 5,
    "shouldnt": 6,
    "wouldnt": 5,
    "mustnt": 4,
    "neednt": 4,
    "darent": 4,
    "aint": 2,
    # Pronoun + 'd (unambiguous)
    "youd": 3,
    "theyd": 4,
    # Pronoun + 'll (unambiguous; 'ill', 'well', 'shell' omitted)
    "youll": 3,
    "theyll": 4,
    "itll": 2,
    "thatll": 4,
}

# Explicit safeguards: English words or abbreviations that MUST NEVER be decomposed
SAFEGUARD_WORDS = {"id", "wed", "were", "ill", "well", "shell", "canton", "cantor"}


def split_informal_contraction(s: str) -> list:
    """
    Split informal English contractions without apostrophes (e.g. Ive -> ['I', 've'],
    dont -> ['do', 'nt'], didnt -> ['did', 'nt']) into constituent sub-tokens.
    Preserves casing of original slices.
    """
    s = strip_invisible_chars(s)
    if not s or any(ch in APOSTROPHE_CHARS for ch in s):
        return []
    lower_s = utf8_to_lower(s)
    if lower_s in SAFEGUARD_WORDS:
        return []
    if lower_s in INFORMAL_CONTRACTIONS:
        split_idx = INFORMAL_CONTRACTIONS[lower_s]
        return [s[:split_idx], s[split_idx:]]
    return []


def _sub_logical_idx(base_logical_idx: int, sub_step: int) -> float:
    """Return a strictly increasing sub-token logical_idx in (base, base + 1)."""
    if sub_step <= 9:
        return round(base_logical_idx + sub_step * 0.1, 4)
    extra = sub_step - 9
    return base_logical_idx + 0.9 + 0.1 * (extra / (extra + 1))


def _is_ass_tag_start(chars: list, i: int, n: int) -> bool:
    return chars[i] == "{" and i + 1 < n and chars[i + 1] == "\\"


def _is_ws_char(ch: str) -> bool:
    return ch.isspace() or ch == "\u00a0"


def _is_linebreak_escape(chars: list, i: int, n: int) -> bool:
    return chars[i] == "\\" and i + 1 < n and chars[i + 1] in ("N", "n", "h")


def _scan_ass_tag(chars: list, i: int, n: int) -> tuple[str, int]:
    start = i
    while i < n and chars[i] != "}":
        i += 1
    if i < n:
        i += 1
    return "".join(chars[start:i]), i


def _scan_whitespace(chars: list, i: int, n: int) -> tuple[str, int]:
    start = i
    while i < n and _is_ws_char(chars[i]):
        i += 1
    return "".join(chars[start:i]), i


def _is_intra_word_sep(chars: list, i: int, n: int, allow_connectors: bool) -> bool:
    if i + 1 >= n or not is_word_char(chars[i + 1]):
        return False
    if chars[i] in APOSTROPHE_CHARS:
        return True
    return allow_connectors and chars[i] in ("_", ".")


def _scan_word_chars(chars: list, i: int, n: int, allow_connectors: bool = False) -> tuple[str, int]:
    start = i
    while i < n and (is_word_char(chars[i]) or _is_intra_word_sep(chars, i, n, allow_connectors)):
        i += 1
    return "".join(chars[start:i]), i


def _expand_word_subunits(raw_word: str) -> tuple[list, bool]:
    camel_parts = split_camel_case(raw_word)
    if len(camel_parts) > 1:
        return camel_parts, True
    contraction_parts = split_informal_contraction(raw_word)
    if len(contraction_parts) > 1:
        return contraction_parts, True
    return [raw_word], False


def _is_clean_unit_char(ch: str) -> bool:
    return ch.isalnum() or ch in APOSTROPHE_CHARS or ch in WORD_CHARS


def _build_word_subtoken(unit: str, logical_idx: int, visual_idx: int, comp_id) -> dict:
    sub_tok = {
        "text": unit,
        "is_word": True,
        "logical_idx": logical_idx,
        "visual_idx": visual_idx,
    }
    if comp_id is not None:
        sub_tok["compound_id"] = comp_id
    cleaned_text = "".join(ch for ch in unit if _is_clean_unit_char(ch))
    sub_tok["lower_clean"] = utf8_to_lower(cleaned_text)
    return sub_tok


def _append_word_tokens(raw_word: str, state: dict, tokens: list) -> None:
    sub_units, is_compound = _expand_word_subunits(raw_word)
    comp_id = None
    if is_compound:
        comp_id = state["compound_id"]
        state["compound_id"] += 1
    for unit in sub_units:
        tokens.append(_build_word_subtoken(unit, state["logical_idx"], state["visual_idx"], comp_id))
        state["logical_idx"] += 1
        state["visual_idx"] += 1
        state["sub_step"] = 0


def _append_separator_token(text: str, state: dict, tokens: list, *, assign_logical: bool) -> None:
    logical_idx = None
    if assign_logical:
        state["sub_step"] += 1
        logical_idx = _sub_logical_idx(state["logical_idx"] - 1, state["sub_step"])
    tokens.append(
        {
            "text": text,
            "is_word": False,
            "logical_idx": logical_idx,
            "visual_idx": state["visual_idx"],
        }
    )
    state["visual_idx"] += 1


def _consume_internal_step(chars: list, i: int, n: int, keep_spaces: bool, state: dict, tokens: list) -> int:
    if _is_ass_tag_start(chars, i, n):
        tag_text, next_i = _scan_ass_tag(chars, i, n)
        _append_separator_token(tag_text, state, tokens, assign_logical=False)
        return next_i
    if _is_ws_char(chars[i]):
        ws_text, next_i = _scan_whitespace(chars, i, n)
        if keep_spaces:
            _append_separator_token(ws_text, state, tokens, assign_logical=True)
        return next_i
    if is_word_char(chars[i]):
        raw_word, next_i = _scan_word_chars(chars, i, n, allow_connectors=False)
        _append_word_tokens(raw_word, state, tokens)
        return next_i
    if _is_linebreak_escape(chars, i, n):
        _append_separator_token(chars[i] + chars[i + 1], state, tokens, assign_logical=True)
        return i + 2
    _append_separator_token(chars[i], state, tokens, assign_logical=True)
    return i + 1


def build_word_list_internal(text: str, keep_spaces: bool = False) -> list:
    """Scanner-parser: tokenizes text into atoms matching Lua text_utils.lua build_word_list_internal."""
    tokens = []
    text = strip_invisible_chars(text)
    if not text:
        return tokens
    chars = list(text)
    i = 0
    n = len(chars)
    state = {"logical_idx": 1, "sub_step": 0, "visual_idx": 1, "compound_id": 1}
    while i < n:
        i = _consume_internal_step(chars, i, n, keep_spaces, state, tokens)
    return tokens


def build_word_list(text: str) -> list:
    """Returns list of plain word strings extracted from text."""
    tokens = build_word_list_internal(text, False)
    return [t["text"] for t in tokens if t["is_word"]]


def _consume_orthographic_step(chars: list, i: int, n: int, visual_idx: int) -> tuple[dict, int]:
    if _is_ass_tag_start(chars, i, n):
        tok_text, next_i = _scan_ass_tag(chars, i, n)
        return {"text": tok_text, "is_word": False, "visual_idx": visual_idx}, next_i
    if _is_ws_char(chars[i]):
        tok_text, next_i = _scan_whitespace(chars, i, n)
        return {"text": tok_text, "is_word": False, "visual_idx": visual_idx}, next_i
    if is_word_char(chars[i]):
        tok_text, next_i = _scan_word_chars(chars, i, n, allow_connectors=True)
        return {"text": tok_text, "is_word": True, "visual_idx": visual_idx}, next_i
    if _is_linebreak_escape(chars, i, n):
        return {"text": chars[i] + chars[i + 1], "is_word": False, "visual_idx": visual_idx}, i + 2
    return {"text": chars[i], "is_word": False, "visual_idx": visual_idx}, i + 1


def build_orthographic_token_spans(text: str) -> list:
    """Tokenizes text into top-level orthographic words and delimiters without camelCase decomposition."""
    tokens = []
    text = strip_invisible_chars(text)
    if not text:
        return tokens
    chars = list(text)
    i = 0
    n = len(chars)
    curr_visual_idx = 1
    while i < n:
        token, i = _consume_orthographic_step(chars, i, n, curr_visual_idx)
        tokens.append(token)
        curr_visual_idx += 1
    return tokens


def build_orthographic_word_list(text: str) -> list:
    """Returns list of top-level orthographic word strings extracted from text."""
    tokens = build_orthographic_token_spans(text)
    return [t["text"] for t in tokens if t["is_word"]]


def split_camel_case(s: str) -> list:
    """Split camelCase, PascalCase, or uppercase acronym boundaries into constituent words."""
    s = strip_invisible_chars(s)
    if not s:
        return []
    if _ACRONYM_RE.match(s):
        return [s]
    return [p for p in _CAMEL_CASE_RE.findall(s) if p]


def decompose_identifier(s: str) -> list:
    """
    Decompose composite identifiers across snake_case (_), kebab-case (-), dot (.),
    syntax delimiters/brackets, slashes/symbols, and camelCase boundaries.
    """
    s = strip_invisible_chars(s)
    if not s:
        return []
    raw_parts = re.split(r'[_.\-/:#@\\()\[\]{}"\'<>]+', s)
    result = []
    for raw in raw_parts:
        if not raw:
            continue
        camel_parts = split_camel_case(raw)
        if len(camel_parts) > 1:
            result.append(raw)
            result.extend(camel_parts)
        else:
            contraction_parts = split_informal_contraction(raw)
            if len(contraction_parts) > 1:
                result.append(raw)
                result.extend(contraction_parts)
            else:
                result.append(raw)
    return result


def extract_identifier_subtokens(s: str) -> list:
    """
    Extract constituent subtokens from composite identifiers strictly preserving left-to-right appearance order.
    """
    s = strip_invisible_chars(s)
    if not s:
        return []
    raw_parts = re.split(r'[_.\-/:#@\\()\[\]{}"\'<>]+', s)
    result = []
    for raw in raw_parts:
        if not raw:
            continue
        camel_parts = split_camel_case(raw)
        if len(camel_parts) > 1:
            result.extend(camel_parts)
        else:
            contraction_parts = split_informal_contraction(raw)
            if contraction_parts:
                result.extend(contraction_parts)
            else:
                result.append(raw)
    return result
