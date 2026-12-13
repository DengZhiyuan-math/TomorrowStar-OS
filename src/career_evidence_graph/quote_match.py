"""Find a model's quote in its source text, ignoring typography only (2026-11-24).

Quote checks exist so a model cannot cite words the source does not contain. Typed
apostrophes, dashes, full-width letters, ellipsis glyphs, case, line breaks and a
captured ``{{:}}`` colon are typography, and each such slip had rejected a whole
analysis or résumé. Matching here folds those away and still returns the source's
own characters; a changed word, number or truncated token still fails.
"""

from __future__ import annotations

import re
import unicodedata

_SINGLE = "‘’‚‛′´`"
_DOUBLE = "“”„‟″«»"
_DASH = "‐‑‒–—―−﹘﹣－"
# A match may not start or end inside a word, number or operator (``C++``, ``1.5``).
_JOINED = re.compile(r"[\w+#*/<>=&|%^~-]")


def _fold_char(char):
    if char in _SINGLE:
        return "'"
    if char in _DOUBLE:
        return '"'
    if char in _DASH:
        return "-"
    return unicodedata.normalize("NFKC", char).casefold()


def fold(text):
    """Folded text and, for each folded character, its source index."""
    out, origin = [], []
    text = str(text)
    index = 0
    while index < len(text):
        if text.startswith("{{:}}", index):
            out.append(":")
            origin.append(index)
            index += 5
            continue
        char = text[index]
        if char.isspace():
            if out and out[-1] != " ":
                out.append(" ")
                origin.append(index)
            index += 1
            continue
        for piece in _fold_char(char):
            out.append(piece)
            origin.append(index)
        index += 1
    return "".join(out), origin


def _bounded(text, start, end):
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    if before and (
        _JOINED.match(before)
        or before == "."
        and start > 1
        and text[start - 2].isalnum()
        or before == ","
        and start > 1
        and text[start - 2].isdigit()
    ):
        return False
    return not (
        after
        and (
            _JOINED.match(after)
            or after == "."
            and end + 1 < len(text)
            and text[end + 1].isalnum()
            or after == ","
            and end + 1 < len(text)
            and text[end + 1].isdigit()
        )
    )


def quote_span(text, quote, start=0):
    """(start, end) of ``quote`` in ``text`` from ``start``, or None.

    Exact text wins; otherwise the first typography-folded match on token boundaries.
    """
    text, quote = str(text), str(quote)
    if not quote.strip():
        return None
    exact = text.find(quote, start)
    if exact >= 0:
        return exact, exact + len(quote)
    folded, origin = fold(text)
    wanted = fold(quote)[0].strip()
    if not wanted:
        return None
    position = next((i for i, source in enumerate(origin) if source >= start), len(folded))
    while (found := folded.find(wanted, position)) >= 0:
        end = found + len(wanted)
        if _bounded(folded, found, end):
            last = origin[end - 1]
            stop = last + (5 if text.startswith("{{:}}", last) else 1)
            return origin[found], stop
        position = found + 1
    return None


# Opt-in tolerances beyond typography, each named by the caller that needs it.
_TOLERANCES = frozenset({"sentences", "trailing", "elided", "shortened", "reworded"})


def locate(text, quote, allow=frozenset()):
    """Where a Source Quote sits in ``text``: (start, end, how), or None.

    ``how`` names the tolerance that found it: ``exact`` or ``typography``. Further
    tolerances are opt-in per caller through ``allow``; callers store ``text[start:end]``.
    """
    if unknown := set(allow) - _TOLERANCES:
        raise ValueError(f"unknown quote tolerance: {sorted(unknown)}")
    text, quote = str(text), str(quote)
    span = quote_span(text, quote)
    if span is not None:
        start, end = span
        return start, end, "exact" if text[start:end] == quote else "typography"
    if "sentences" in allow and (found := _whole_sentences(text, quote)):
        return found
    # A JD quote cut mid-line ending with its own period (2026-11-10, Capco:
    # "... with drift detection." for "... with drift detection, performance ...").
    trimmed = quote.rstrip(".;:,!? ")
    if "trailing" in allow and trimmed != quote and (span := quote_span(text, trimmed)):
        return *span, "trailing"
    if "elided" in allow and (found := _elided(text, quote)):
        return found
    words = _words(quote)
    if "elided" in allow and (passage := _gapped(text, words)):
        return _passage_span(text, passage, "elided")
    if "shortened" in allow and (passage := _shortened(text, words)):
        return _passage_span(text, passage, "shortened")
    if "reworded" in allow and "\n" not in quote.strip() and (passage := _reworded(text, words)):
        return _passage_span(text, passage, "reworded")
    return None


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _whole_sentences(text, quote):
    """Whole source sentences in their order, others skipped between them.

    2026-11-18 (Exa): the letter writer twice quoted a fact without one middle
    sentence; each sentence was exact. A reworded or partial sentence still fails.
    """
    start = first = None
    for sentence in _SENTENCE_END.split(quote.strip()):
        if sentence[-1:] not in ".!?":
            return None
        position = start or 0
        while (span := quote_span(text, sentence, position)) is not None:
            found, end = span
            if (found == 0 or re.search(r"[.!?]\s+$", text[:found])) and re.match(
                r"\s|$", text[end:]
            ):
                break
            position = found + 1
        if span is None:
            return None
        first = found if first is None else first
        start = end
    return first, start, "sentences"


def owning_source(quote, texts, allow=frozenset()):
    """The one key in ``texts`` whose text holds ``quote``; None when none or several do."""
    owners = [key for key, text in texts.items() if locate(text, quote, allow) is not None]
    return owners[0] if len(owners) == 1 else None


def _elided(text, quote):
    """A quote eliding words with "..." names the passage from its first to last piece.

    2026-11-04: "a Master's ... in Computer Science"; the pieces occur in order within
    one paragraph.
    """
    pieces = [piece.strip() for piece in re.split(r"\.\.\.|\u2026", quote) if piece.strip()]
    if len(pieces) < 2:
        return None
    spans, start = [], 0
    for piece in pieces:
        if (found := quote_span(text, piece, start)) is None:
            return None
        spans.append(found)
        start = found[1]
    if "\n" in text[spans[0][0] : spans[-1][1]]:
        return None
    return spans[0][0], spans[-1][1], "elided"


def _gapped(text, wanted):
    """The one JD line or sentence a quote shortens by one unmarked middle gap.

    2026-12-13: "Analytical Problem Solving: Ability to maintain data reliability ..."
    for the JD's "... Ability to explore unknown datasets, validate retrieval results and
    maintain data reliability ...". The words before and after the gap are the passage's
    own, in place, as with an elision written "..."; more than one passage names none.
    """
    passages = set()
    for passage in _passages(text):
        have = _words(passage)
        gap = len(have) - len(wanted)
        if gap < 1:
            continue
        head = next(
            (i for i, (a, b) in enumerate(zip(wanted, have, strict=False)) if a != b),
            len(wanted),
        )
        if 0 < head < len(wanted) and wanted[head:] == have[head + gap :]:
            passages.add(passage)
    shortest = min(passages, key=len, default=None)
    if shortest is not None and all(shortest in passage for passage in passages):
        return shortest
    return None


def _words(text):
    return [word.strip(".,;:").casefold() for word in text.split() if word.strip(".,;:")]


def _passages(text):
    for line in text.splitlines():
        yield from {line.strip(), *re.split(r"(?<=[.!?;])\s+", line.strip())}


def _passage_span(text, passage, how):
    start = text.find(passage)
    return start, start + len(passage), how


def _shortened(text, wanted):
    """The one JD line or sentence a quote shortens by dropping a few of its words.

    2026-11-09, UniDistance: "Experience with continuous integration (CI) ..." for the
    JD's "Experience in working with continuous integration (CI) ...". The quote's words
    occur in order and cover at least 80% of the passage; a changed word or more than
    one such passage names none.
    """

    def in_order(needle, haystack):
        remaining = iter(haystack)
        return all(word in remaining for word in needle)

    if len(wanted) < 3:
        return None
    passages = set()
    for passage in _passages(text):
        have = _words(passage)
        if have and len(wanted) >= 0.8 * len(have) and in_order(wanted, have):
            passages.add(passage)
    # A sentence and its own line can both match; the sentence is the passage named.
    shortest = min(passages, key=len, default=None)
    if shortest is not None and all(shortest in passage for passage in passages):
        return shortest
    return None


# A JD's "We're hiring" becomes the model's "You're hiring" (2026-11-18, DeepJudge).
PRONOUNS = {
    pronoun + suffix
    for pronoun in ("we", "you", "they", "our", "your", "their")
    for suffix in ("", "'re", "\u2019re", "'ll", "\u2019ll", "'ve", "\u2019ve")
}
# "Experience with MySQL" for the JD's "Experience in MySQL" (2026-12-11, NCR Voyix).
PREPOSITIONS = {"with", "within", "from", "into", "onto", "upon", "about"}


def _reworded(text, wanted):
    """The one JD sentence a quote rewords lightly (2026-11-26, Thomson Reuters:
    "Be an Innovative: ..." for "Be Innovative: ...", "You are an adaptable learner"
    for "We are seeking an adaptable learner"). It is named only when it is clearly the
    closest sentence and every word longer than three letters occurs in it.
    """
    from difflib import SequenceMatcher

    if len(wanted) < 3:
        return None
    content = {word for word in wanted if len(word) > 3} - PRONOUNS - PREPOSITIONS
    scored = []
    for passage in _passages(text):
        have = _words(passage)
        # Only short function words may differ ("an", "you"); a changed content word
        # ("staging" for "production") names no sentence.
        if have and content <= set(have):
            scored.append((SequenceMatcher(None, wanted, have).ratio(), passage))
    scored.sort(key=lambda row: row[0], reverse=True)
    if not scored or scored[0][0] < 0.8:
        return None
    best = scored[0][1]
    # A line and its own sentence may tie; another passage close behind is ambiguous.
    if any(score > scored[0][0] - 0.1 and best not in passage for score, passage in scored[1:]):
        return None
    return best
