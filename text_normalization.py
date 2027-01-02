"""Reusable, Unicode-aware L1 text normalization and hygiene validation.

Preserves L0 raw exports untouched while ensuring all L1/L2/L3 public text fields:
- use Unicode NFC normalization (preserving ``™``, ``®``, ``‑``, CJK, accents,
  and emoji variation selectors such as ``U+FE0F``),
- strip disallowed control characters (``Cc`` except ``\\n``/``\\r``/``\\t`` on
  multiline fields), ``Zl``/``Zp`` line/paragraph separators, and ``U+FFFD``,
- strip format characters (``Cf``) context-awarely: unconditionally removing
  BOM (``U+FEFF``), ZWSP (``U+200B``), soft hyphen (``U+00AD``), word joiner
  (``U+2060``), bidi controls, **any run of 2+ consecutive ``Cf`` characters**,
  and any ``U+200C``/``U+200D`` not validly placed inside an emoji ZWJ sequence
  or complex/Indic script context (preserving legitimate Persian/Indic ZWNJ and
  emoji ZWJ sequences), and
- normalize non-ASCII space separators (``Zs``, e.g., ``U+00A0`` NBSP) to ASCII
  spaces and collapse redundant whitespace on single-line fields.

Both normalization and validation share the same character-level rules so they
cannot drift apart.
"""

from __future__ import annotations

import unicodedata
from typing import Any

ZWNJ = "\u200c"
ZWJ = "\u200d"
REPLACEMENT_CHAR = "\ufffd"


def _is_emoji_join_neighbor(ch: str) -> bool:
    """Return True if *ch* can legitimately participate in an emoji ZWJ sequence."""
    cp = ord(ch)
    return (
        0x1F1E6 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x2B00 <= cp <= 0x2BFF
        or cp in (0x200D, 0x20E3, 0xFE0F, 0x203C, 0x2049, 0x2122, 0x2139, 0x2194)
        or (0x2195 <= cp <= 0x2199)
        or cp in (0x21A9, 0x21AA, 0x25AA, 0x25AB, 0x25B6, 0x25C0, 0x25FB, 0x25FC)
        or cp in (0x25FD, 0x25FE, 0x2934, 0x2935, 0x3030, 0x303D, 0x3297, 0x3299)
        or (0x1F3FB <= cp <= 0x1F3FF)  # skin-tone modifiers
    )


def _is_indic_or_sinhala(ch: str) -> bool:
    """Return True if *ch* belongs to an Indic or Sinhala Unicode block."""
    cp = ord(ch)
    return 0x0900 <= cp <= 0x0DFF


def _is_zwnj_script_char(ch: str) -> bool:
    """Return True if *ch* belongs to a script where ZWNJ is orthographically valid."""
    cp = ord(ch)
    return (
        0x0600 <= cp <= 0x06FF  # Arabic / Persian / Urdu / Kurdish
        or 0x0750 <= cp <= 0x077F  # Arabic Supplement
        or 0x08A0 <= cp <= 0x08FF  # Arabic Extended-A
        or 0xFB50 <= cp <= 0xFDFF  # Arabic Presentation Forms-A
        or 0xFE70 <= cp <= 0xFEFF  # Arabic Presentation Forms-B (BOM filtered)
        or 0x0700 <= cp <= 0x074F  # Syriac
        or 0x0780 <= cp <= 0x07BF  # Thaana
        or 0x0900 <= cp <= 0x0DFF  # Devanagari through Sinhala (Indic scripts)
    )


def _is_allowed_cf_at(text: str, idx: int) -> bool:
    """Return True if a ``Cf`` character at *idx* has a valid script/emoji context.

    Runs of 2 or more consecutive ``Cf`` characters are always rejected so vendor
    steganographic watermarks (such as AWS Skill Builder's alternating ZWJ/ZWNJ
    bit-streams) are stripped unconditionally.
    """
    ch = text[idx]
    if ch not in (ZWNJ, ZWJ):
        return False

    length = len(text)
    if idx == 0 or idx >= length - 1:
        return False

    # Reject any run of 2+ consecutive Cf characters.
    prev_ch = text[idx - 1]
    next_ch = text[idx + 1]
    if unicodedata.category(prev_ch) == "Cf" or unicodedata.category(next_ch) == "Cf":
        return False

    if ch == ZWJ:
        # Allow skin-tone modifiers / VS16 on the left of ZWJ when anchored to emoji.
        left_idx = idx - 1
        while left_idx > 0 and (
            text[left_idx] in ("\ufe0e", "\ufe0f")
            or 0x1F3FB <= ord(text[left_idx]) <= 0x1F3FF
        ):
            left_idx -= 1
        left_ch = text[left_idx]
        if _is_emoji_join_neighbor(left_ch) and _is_emoji_join_neighbor(next_ch):
            return True
        return _is_indic_or_sinhala(prev_ch) and _is_indic_or_sinhala(next_ch)

    # ch == ZWNJ
    if prev_ch == "\ufeff" or next_ch == "\ufeff":
        return False
    return _is_zwnj_script_char(prev_ch) and _is_zwnj_script_char(next_ch)


def normalize_text(value: Any, *, multiline: bool = False) -> str:
    """Normalize text for L1/L2/L3 public credential fields.

    Uses Unicode NFC (never NFKC) so legitimate symbols such as ``™``, ``®``,
    ``‑``, CJK text, accented Latin characters, and emoji variation selectors
    remain intact.
    """
    if value is None:
        return ""
    raw = str(value)
    if not raw:
        return ""

    text = unicodedata.normalize("NFC", raw)
    out: list[str] = []

    for idx, ch in enumerate(text):
        cat = unicodedata.category(ch)
        if ch == REPLACEMENT_CHAR:
            continue
        if cat == "Cf":
            if _is_allowed_cf_at(text, idx):
                out.append(ch)
            continue
        if cat == "Cc":
            if multiline and ch in ("\n", "\r", "\t"):
                out.append(ch)
            elif not multiline and ch in ("\n", "\r", "\t"):
                out.append(" ")
            continue
        if cat in ("Zl", "Zp"):
            out.append("\n" if multiline else " ")
            continue
        if cat == "Zs" and ch != " ":
            out.append(" ")
            continue
        out.append(ch)

    cleaned = "".join(out)
    if multiline:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        return "\n".join(line.rstrip() for line in cleaned.split("\n")).strip()
    return " ".join(cleaned.split())


def normalize_text_list(items: Any) -> list[str]:
    """Normalize a list (or single string) of single-line text labels."""
    if isinstance(items, list):
        cleaned: list[str] = []
        for item in items:
            if isinstance(item, dict):
                candidate = item.get("name") or item.get("title")
                norm = normalize_text(candidate)
            elif isinstance(item, str):
                norm = normalize_text(item)
            else:
                continue
            if norm:
                cleaned.append(norm)
        return list(dict.fromkeys(cleaned))
    if isinstance(items, str):
        norm = normalize_text(items)
        return [norm] if norm else []
    return []


def find_disallowed_invisible_chars(
    value: str, *, multiline: bool = False
) -> list[tuple[int, str, str]]:
    """Return ``(index, 'U+XXXX', category)`` entries violating text hygiene rules."""
    if not value:
        return []
    issues: list[tuple[int, str, str]] = []
    for idx, ch in enumerate(value):
        cat = unicodedata.category(ch)
        if ch == REPLACEMENT_CHAR:
            issues.append((idx, f"U+{ord(ch):04X}", cat))
        elif cat == "Cf":
            if not _is_allowed_cf_at(value, idx):
                issues.append((idx, f"U+{ord(ch):04X}", cat))
        elif cat == "Cc":
            if not (multiline and ch in ("\n", "\r", "\t")):
                issues.append((idx, f"U+{ord(ch):04X}", cat))
        elif cat in ("Zl", "Zp") or (cat == "Zs" and ch != " "):
            issues.append((idx, f"U+{ord(ch):04X}", cat))
    return issues


def normalize_claim_key_text(value: Any) -> str:
    """Normalize text for cross-provider claim-ID hashing without discarding non-ASCII.

    ASCII titles produce the exact same token string as the legacy
    ``re.sub(r'[^a-z0-9]+', ' ', s.lower()).strip()`` logic, while non-ASCII
    scripts (e.g., CJK, Cyrillic, Arabic, accented Latin) are preserved instead
    of collapsing to empty or partial strings.
    """
    cleaned = normalize_text(value).casefold()
    if not cleaned:
        return ""
    buf: list[str] = []
    prev_space = True
    for ch in cleaned:
        if ch.isalnum() or unicodedata.category(ch) == "Mn":
            buf.append(ch)
            prev_space = False
        elif not prev_space:
            buf.append(" ")
            prev_space = True
    return "".join(buf).strip()
