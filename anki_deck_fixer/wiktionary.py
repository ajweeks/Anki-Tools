"""Fetch sv.wiktionary.org entries and reduce them to a compact digest for the LLM prompt.

Only the ==Svenska== section is kept, and within it only what helps write a card:
senses, short example sentences, synonyms, constructions, phrases, related words,
explicit conjugations and the English translations. Everything else (other
languages' translations, compounds, etymology, citations, images, refs) is dropped.
"""

import re
import threading
from typing import Dict, List, Optional, Tuple

import requests

API_URL = "https://sv.wiktionary.org/w/api.php"
USER_AGENT = "anki-deck-fixer/1.0 (personal flashcard tool)"
REQUEST_TIMEOUT = 15
# The API accepts at most 50 titles per query
MAX_TITLES_PER_REQUEST = 50

# Example sentences longer than this are usually literary quotes, not card material
MAX_EXAMPLE_CHARS = 140
MAX_EXAMPLES_PER_SENSE = 4
# Very common words (e.g. "ta") have 30+ senses; the rarest ones are listed last
MAX_SENSES = 15
MAX_LIST_ITEMS = 8

# Sub-line templates worth keeping, and the label they get in the digest
INFO_TEMPLATES = {
    "synonymer": "syn",
    "antonymer": "antonymer",
    "konstr": "konstruktion",
    "fraser": "fraser",
    "besläktade ord": "besläktade ord",
    "grammatik": "grammatik",
}
# Everything else on a sub-line (etymologi, sammansättningar, citat, hyponymer, ...) is dropped

TRAILING_PREPOSITIONS = {
    "av", "efter", "för", "i", "med", "mot", "om", "på", "till", "under", "vid", "åt", "över",
}

_cache: Dict[str, Optional[str]] = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Wikitext helpers


def _split_template_args(inner: str) -> List[str]:
    """Split a template body on top-level pipes (ignoring pipes inside [[...]] / {{...}})."""
    parts, depth_sq, depth_br, start = [], 0, 0, 0
    i = 0
    while i < len(inner):
        two = inner[i : i + 2]
        if two == "[[":
            depth_sq += 1
            i += 2
            continue
        if two == "]]":
            depth_sq -= 1
            i += 2
            continue
        if two == "{{":
            depth_br += 1
            i += 2
            continue
        if two == "}}":
            depth_br -= 1
            i += 2
            continue
        if inner[i] == "|" and depth_sq == 0 and depth_br == 0:
            parts.append(inner[start:i])
            start = i + 1
        i += 1
    parts.append(inner[start:])
    return parts


def _find_templates(text: str) -> List[Tuple[int, int]]:
    """Return (start, end) spans of top-level {{...}} templates."""
    spans, depth, start = [], 0, -1
    i = 0
    while i < len(text) - 1:
        two = text[i : i + 2]
        if two == "{{":
            if depth == 0:
                start = i
            depth += 1
            i += 2
            continue
        if two == "}}" and depth > 0:
            depth -= 1
            i += 2
            if depth == 0:
                spans.append((start, i))
            continue
        i += 1
    return spans


def _positional(args: List[str]) -> List[str]:
    return [a.strip() for a in args if "=" not in a.split("[[")[0]]


def _named(args: List[str]) -> Dict[str, str]:
    out = {}
    for a in args:
        head = a.split("[[")[0]
        if "=" in head:
            key, _, value = a.partition("=")
            out[key.strip()] = value.strip()
    return out


def _render_template(name: str, args: List[str]) -> str:
    """Render a template we understand to plain text; unknown templates vanish."""
    name = name.strip()
    pos = _positional(args)
    named = _named(args)
    if name == "tagg":
        tags = [t for t in pos if t]
        if named.get("text"):
            tags.append(named["text"])
        return f"({', '.join(clean_inline(t) for t in tags)})" if tags else ""
    if name in ("länk", "l"):
        return clean_inline(pos[1]) if len(pos) > 1 else ""
    if name == "g-länk":
        return clean_inline(pos[-1]) if pos else ""
    if name in ("ö", "ö+"):
        return clean_inline(pos[1]) if len(pos) > 1 else ""
    if name in ("uttal", "ipa"):
        return ""
    return ""


def _expand_templates(text: str) -> str:
    out, last = [], 0
    for start, end in _find_templates(text):
        out.append(text[last:start])
        inner = text[start + 2 : end - 2]
        parts = _split_template_args(inner)
        out.append(_render_template(parts[0], parts[1:]))
        last = end
    out.append(text[last:])
    return "".join(out)


def clean_inline(text: str, keep_bold: bool = False) -> str:
    """Strip wiki markup from a fragment of text."""
    text = re.sub(r"<ref[^>]*/>", "", text)
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = _expand_templates(text)
    # [[target|label]] -> label, [[target]] -> target
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    # External links [url label] -> label
    text = re.sub(r"\[https?://\S+\s+([^\]]*)\]", r"\1", text)
    if keep_bold:
        text = re.sub(r"'''(.+?)'''", r"<i>\1</i>", text)
        # Keep whitespace outside the tags: "<i>ord </i>x" -> "<i>ord</i> x"
        text = re.sub(r"<i>(\s*)(.*?)(\s*)</i>", r"\1<i>\2</i>\3", text)
    text = text.replace("'''", "").replace("''", "")
    text = re.sub(r"<(?!/?i>)[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _truncate_list(text: str) -> str:
    items = [i.strip() for i in text.split(",") if i.strip()]
    if len(items) > MAX_LIST_ITEMS:
        return ", ".join(items[:MAX_LIST_ITEMS]) + ", …"
    return ", ".join(items)


def _sub_template(line: str) -> Optional[Tuple[str, List[str]]]:
    """If the line is a single {{template}}, return (name, args)."""
    line = line.strip()
    spans = _find_templates(line)
    if len(spans) == 1 and spans[0] == (0, len(line)):
        parts = _split_template_args(line[2:-2])
        return parts[0].strip(), parts[1:]
    return None


def _info_line(line: str) -> Optional[str]:
    """Render a #:{{synonymer|...}}-style line, or None if it is not worth keeping."""
    parsed = _sub_template(line)
    if not parsed:
        return None
    name, args = parsed
    label = INFO_TEMPLATES.get(name)
    if not label:
        return None
    body = clean_inline("|".join(a for a in args if not re.match(r"^\s*\w+\s*=", a)))
    if not body:
        return None
    if name == "grammatik" and len(body) > 200:
        return None
    if name != "konstr":
        body = _truncate_list(body)
    return f"{label}: {body}"


# ---------------------------------------------------------------------------
# Section parsing


def _swedish_section(wikitext: str) -> str:
    m = re.search(r"^==\s*Svenska\s*==\s*$", wikitext, flags=re.MULTILINE)
    if not m:
        return ""
    rest = wikitext[m.end() :]
    nxt = re.search(r"^==[^=].*==\s*$", rest, flags=re.MULTILINE)
    return rest[: nxt.start()] if nxt else rest


def _split_headings(text: str, level: int) -> List[Tuple[str, str]]:
    """Split text into (heading, body) pairs at the given heading level."""
    eq = "=" * level
    pattern = re.compile(rf"^{eq}\s*([^=].*?)\s*{eq}\s*$", flags=re.MULTILINE)
    matches = list(pattern.finditer(text))
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((m.group(1).strip(), text[m.end() : end]))
    return out


def _inflection(line: str) -> Optional[str]:
    parsed = _sub_template(line)
    if not parsed:
        return None
    name, args = parsed
    named = _named(args)
    if name.startswith("sv-verb"):
        forms = [named.get(k) for k in ("pres", "pret", "sup")]
        if all(forms):
            return f"oregelbunden böjning: {', '.join(forms)}"
        return None
    if name.startswith("sv-subst"):
        notes = []
        if name.startswith("sv-subst-n"):
            notes.append("en-ord")
        elif name.startswith("sv-subst-t"):
            notes.append("ett-ord")
        if "oräkn" in name:
            notes.append("oräknebart")
        if name.endswith("-pl") or "plural" in name:
            notes.append("pluraliatantum")
        return ", ".join(notes) if notes else None
    if name.startswith("sv-adj"):
        forms = [named.get(k) for k in ("komp", "superl") if named.get(k)]
        if forms:
            return f"komparation: {', '.join(forms)}"
    return None


def _english_translations(body: str) -> List[str]:
    """Per-sense English translations from an ====Översättningar==== body."""
    out = []
    gloss = ""
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("{{ö-topp"):
            parsed = _sub_template(line)
            pos = _positional(parsed[1]) if parsed else []
            gloss = clean_inline(pos[0]) if pos else ""
        elif line.startswith("*engelska:"):
            words = clean_inline(line[len("*engelska:") :])
            if words:
                out.append(f"[{gloss}] {words}" if gloss else words)
    return out


def _format_pos_section(heading: str, body: str) -> Optional[str]:
    """Format one part-of-speech section, or None if it has no real senses."""
    subsections = _split_headings(body, 4)
    main = body[: body.find("====")] if "====" in body else body
    translations = []
    for sub_heading, sub_body in subsections:
        if sub_heading.lower().startswith("översättning"):
            translations = _english_translations(sub_body)

    header_notes: List[str] = []
    senses: List[Dict] = []
    word_info: List[str] = []

    for raw in main.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.startswith("#:") or line.startswith("#;") or line.startswith("#*"):
            if not senses:
                continue
            content = line[2:].strip()
            if content.startswith("''") and not content.startswith("'''"):
                example = clean_inline(content, keep_bold=True)
                if example and len(example) <= MAX_EXAMPLE_CHARS:
                    if len(senses[-1]["examples"]) < MAX_EXAMPLES_PER_SENSE:
                        senses[-1]["examples"].append(example)
            else:
                info = _info_line(content)
                if info:
                    senses[-1]["info"].append(info)
        elif line.startswith("#"):
            content = line[1:].strip()
            if "{{böjning" in content:
                # "inflected form of ..." senses are not real meanings
                continue
            text = clean_inline(content)
            if text:
                senses.append({"text": text, "examples": [], "info": []})
        elif line.startswith(":"):
            info = _info_line(line[1:].strip())
            if info:
                word_info.append(info)
        elif line.startswith("{{"):
            note = _inflection(line)
            if note and note not in header_notes:
                header_notes.append(note)

    if not senses:
        return None

    lines = [f"{heading}" + (f" ({'; '.join(header_notes)})" if header_notes else "")]
    omitted = max(0, len(senses) - MAX_SENSES)
    for i, sense in enumerate(senses[:MAX_SENSES], 1):
        lines.append(f"{i}. {sense['text']}")
        for ex in sense["examples"]:
            lines.append(f'   ex: "{ex}"')
        for info in sense["info"]:
            lines.append(f"   {info}")
    if omitted:
        lines.append(f"(+{omitted} fler betydelser utelämnade)")
    for info in word_info:
        lines.append(info)
    if translations:
        lines.append("engelska: " + "; ".join(translations))
    return "\n".join(lines)


def digest(wikitext: str, pos_filter: Optional[str] = None) -> str:
    """Reduce a full wikitext page to the Swedish entry digest ('' if none).

    pos_filter limits output to one part of speech (e.g. "Verb") when the
    entry has a matching section; otherwise all sections are returned.
    """
    swedish = _swedish_section(wikitext)
    if not swedish:
        return ""
    sections = _split_headings(swedish, 3)
    if pos_filter:
        matching = [s for s in sections if s[0].lower() == pos_filter.lower()]
        if matching:
            sections = matching
    parts = [p for p in (_format_pos_section(h, b) for h, b in sections) if p]
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Lookup


def lookup_candidates(front: str) -> Tuple[List[str], Optional[str]]:
    """Work out which page titles to try for a card's Front field.

    Returns (candidate titles in priority order, part-of-speech filter).
    """
    text = re.sub(r"<[^>]+>", " ", front or "")
    text = text.replace("&nbsp;", " ")
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"[.!?,;:\"]+$", "", text.strip())
    text = re.sub(r"\s+", " ", text).strip()

    pos_filter = None
    m = re.match(r"^(att|en|ett)\s+(.+)$", text, flags=re.IGNORECASE)
    if m:
        pos_filter = "Verb" if m.group(1).lower() == "att" else "Substantiv"
        text = m.group(2)

    candidates: List[str] = []

    def add(title: str):
        title = title.strip()
        if title and title not in candidates:
            candidates.append(title)

    # Keep the original case first (abbreviations, proper nouns), then lowercase
    add(text)
    add(text.lower())
    if text.lower().endswith(" sig"):
        add(text[:-4].lower())
    # "berätta för", "benägen till": the entry is under the head word
    words = text.split()
    if len(words) == 2 and words[1].lower() in TRAILING_PREPOSITIONS:
        add(words[0].lower())
    # Otherwise no fallback to the first word of a phrase: "ta ut dagar" -> "ta" would
    # send a huge, irrelevant entry
    return candidates, pos_filter


def _fetch_pages(titles: List[str]) -> Dict[str, Optional[str]]:
    """Fetch raw wikitext for titles (cached). Missing pages map to None."""
    result: Dict[str, Optional[str]] = {}
    with _cache_lock:
        todo = [t for t in titles if t not in _cache]
        for t in titles:
            if t in _cache:
                result[t] = _cache[t]

    for i in range(0, len(todo), MAX_TITLES_PER_REQUEST):
        chunk = todo[i : i + MAX_TITLES_PER_REQUEST]
        response = requests.get(
            API_URL,
            params={
                "action": "query",
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "titles": "|".join(chunk),
                "redirects": 1,
                "format": "json",
                "formatversion": 2,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        query = response.json().get("query", {})

        # Map each requested title through normalization/redirects to its final page
        alias = {t: t for t in chunk}
        for step in ("normalized", "redirects"):
            mapping = {e["from"]: e["to"] for e in query.get(step, [])}
            alias = {t: mapping.get(a, a) for t, a in alias.items()}

        pages = {}
        for page in query.get("pages", []):
            revs = page.get("revisions") or []
            content = revs[0].get("slots", {}).get("main", {}).get("content") if revs else None
            pages[page.get("title")] = content

        with _cache_lock:
            for t in chunk:
                _cache[t] = pages.get(alias[t])
                result[t] = _cache[t]
    return result


def lookup_cards(fronts: Dict[str, str]) -> Dict[str, Tuple[str, str]]:
    """Look up many cards at once.

    fronts maps a card key (e.g. note id) to its Front field. Returns a map
    from card key to (matched page title, digest) for cards that were found.
    Raises requests.RequestException on network/API failure.
    """
    plans = {key: lookup_candidates(front) for key, front in fronts.items()}
    all_titles = sorted({t for cands, _ in plans.values() for t in cands})
    if not all_titles:
        return {}
    pages = _fetch_pages(all_titles)

    found = {}
    for key, (candidates, pos_filter) in plans.items():
        for title in candidates:
            wikitext = pages.get(title)
            if not wikitext:
                continue
            text = digest(wikitext, pos_filter)
            if text:
                found[key] = (title, text)
                break
    return found


if __name__ == "__main__":
    import sys

    words = sys.argv[1:]
    if not words:
        print("usage: python wiktionary.py 'Att skära' 'En möda' ...")
        sys.exit(1)
    results = lookup_cards({w: w for w in words})
    for w in words:
        print(f"===== {w}")
        if w in results:
            title, text = results[w]
            print(f"(page: {title}, {len(text)} chars)")
            print(text)
        else:
            print("(not found)")
        print()
