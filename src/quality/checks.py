"""Pure policy and quality checks. No network and no database.

Each check returns a list of Findings. Rules verified December 2026:
- AI use must be disclosed in the listing description, and a production partner
  in the listing: etsy.com/legal/creativity, etsy.com/legal/sellers
- Title up to 140 characters, Etsy advises fewer than 15 words:
  help.etsy.com/hc/en-us/articles/115015628707
- Up to 13 tags of 20 characters: help.etsy.com/hc/articles/360000336307
- Allowed characters: Etsy Open API v3, createDraftListing
- 300 DPI recommended, JPEG or PNG up to 100 MB:
  help.printify.com/hc/en-us/articles/4483617936657
"""
from __future__ import annotations

import difflib
import io
import re
import unicodedata
from dataclasses import dataclass

from src.quality.terms import AMBIGUOUS, BLOCKED

PASS, WARN, FAIL, ERROR = "pass", "warn", "fail", "error"
BLOCKING = frozenset({FAIL, ERROR})

TITLE_MAX_CHARS = 140
TITLE_ADVISED_WORDS = 15      # Etsy: "fewer than 15 words"
TAGS_MAX = 13
TAG_MAX_CHARS = 20

RECOMMENDED_DPI = 300         # Printify's recommendation
MIN_DPI = 100                 # our own floor; Printify publishes no hard minimum
MAX_IMAGE_BYTES = 100 * 1024 * 1024

AI_DISCLOSURE = "AI disclosure: the artwork on this item was created with the use of AI."
PARTNER_DISCLOSURE = (
    "Production: this item is printed and shipped to order by our production "
    "partner, a print-on-demand company."
)


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    message: str


# ── disclosures ───────────────────────────────────────────────────────────────

# Narrow on purpose: these shirts joke about office life, so "a design for people
# who work with AI" must not count as a disclosure.
_AI = r"(?:AI|artificial intelligence)\b"
_MADE = r"(?:created|generated|made|designed|drawn|illustrated|produced)"
_AI_USE = re.compile(
    rf"\b{_MADE}\s+(?:partly\s+|in part\s+)?(?:with|using|by|through)\s+"
    rf"(?:the\s+(?:use|help|assistance)\s+of\s+)?(?:an?\s+)?{_AI}"
    r"|\bAI[- ](?:generated|assisted|created|made)\s+(?:art|artwork|design|graphic|image|illustration)",
    re.IGNORECASE,
)
_AI_DENIAL = re.compile(
    rf"\b(?:not|never|isn't|wasn't)\s+{_MADE}\s+(?:with|by|using|through)\s+(?:an?\s+)?{_AI}"
    rf"|\b{_MADE}\s+without\s+(?:any\s+|the use of\s+)?{_AI}"
    r"|\bno AI\s+(?:was\s+|is\s+)?(?:used|involved)\b|\bAI[- ]free\b",
    re.IGNORECASE,
)
_PARTNER = re.compile(r"\bproduction partner\b|\bprintify\b", re.IGNORECASE)
_HANDMADE = re.compile(r"\bhand[- ]?(?:made|drawn|painted|lettered)\b", re.IGNORECASE)


def with_disclosures(description: str) -> str:
    """Append whichever required disclosure the description does not have yet."""
    text = (description or "").strip()
    missing = [
        line for line, finding in (
            (AI_DISCLOSURE, check_ai_disclosure(text)),
            (PARTNER_DISCLOSURE, check_partner_text(text)),
        ) if finding[0].severity != PASS
    ]
    return "\n\n".join(p for p in (text, "\n".join(missing)) if p)


def check_ai_disclosure(description: str) -> list[Finding]:
    text = description or ""
    if _AI_DENIAL.search(text):
        return [Finding("ai_disclosure", FAIL,
                        "The description says AI was not used, but the artwork is AI-generated.")]
    if not _AI_USE.search(text):
        return [Finding("ai_disclosure", FAIL,
                        "The description does not say the artwork was created with AI. "
                        "Etsy requires this.")]
    return [Finding("ai_disclosure", PASS, "AI use is disclosed in the description.")]


def check_partner_text(description: str) -> list[Finding]:
    if not _PARTNER.search(description or ""):
        return [Finding("partner_text", FAIL,
                        "The description does not mention the production partner.")]
    return [Finding("partner_text", PASS, "The production partner is mentioned.")]


def check_partner_setup(confirmed: bool) -> list[Finding]:
    """Etsy's own "Production partners" field, which text can't satisfy.

    Printify fills it on publish only if a partner named "Printify" already
    exists in the Etsy shop. Otherwise the listing says "Made by seller".
    """
    if not confirmed:
        return [Finding("partner_setup", FAIL,
                        'Add a production partner named "Printify" in Etsy (Shop Manager > '
                        "Settings > Partners you work with), then set "
                        "ETSY_PRODUCTION_PARTNER_CONFIRMED=1 and run the checks again. "
                        "Without the partner, listings are "
                        'published as "Made by seller".')]
    return [Finding("partner_setup", PASS, "The Etsy production partner is confirmed.")]


def check_handmade_claim(title: str, description: str) -> list[Finding]:
    m = _HANDMADE.search(f"{title or ''}\n{description or ''}")
    if m:
        return [Finding("handmade_claim", WARN,
                        f'"{m.group(0)}" may mislead buyers: the art is AI-generated and '
                        "a partner prints the shirt.")]
    return [Finding("handmade_claim", PASS, "No handmade claims.")]


# ── title and tags ────────────────────────────────────────────────────────────

def _bad_title_chars(text: str) -> list[str]:
    return sorted({c for c in text if not (
        c in "™©®" or unicodedata.category(c)[0] in "LP"
        or unicodedata.category(c) in ("Nd", "Sm", "Zs"))})


def _bad_tag_chars(text: str) -> list[str]:
    return sorted({c for c in text if not (
        c in "-'™©®" or unicodedata.category(c)[0] == "L"
        or unicodedata.category(c) in ("Nd", "Zs"))})


def check_title(title: str) -> list[Finding]:
    title = (title or "").strip()
    if not title:
        return [Finding("title", FAIL, "The title is empty.")]
    problems = []
    if len(title) > TITLE_MAX_CHARS:
        problems.append(f"it has {len(title)} characters (limit {TITLE_MAX_CHARS})")
    if bad := _bad_title_chars(title):
        problems.append(f"Etsy does not allow {' '.join(bad)}")
    if repeated := [c for c in "%:&+" if title.count(c) > 1]:
        problems.append(f"Etsy allows {' '.join(repeated)} only once")
    if problems:
        return [Finding("title", FAIL, f"Title: {'; '.join(problems)}.")]
    advice = []
    words = [w for w in title.split() if any(c.isalnum() for c in w)]
    if len(words) >= TITLE_ADVISED_WORDS:
        advice.append(f"it has {len(words)} words, and Etsy advises fewer than {TITLE_ADVISED_WORDS}")
    letters = [c for c in title if c.isalpha()]
    if len(letters) > 10 and all(c.isupper() for c in letters):
        advice.append("it is all capitals")
    if advice:
        return [Finding("title", WARN, f"Title: {'; '.join(advice)}.")]
    return [Finding("title", PASS, "The title is within Etsy's limits.")]


def check_tags(tags: list[str]) -> list[Finding]:
    tags = [str(t).strip() for t in tags]
    if not any(tags):
        return [Finding("tags", FAIL, "There are no tags.")]
    problems = []
    if len(tags) > TAGS_MAX:
        problems.append(f"there are {len(tags)} (limit {TAGS_MAX})")
    for t in tags:
        if not t:
            problems.append("one is blank")
        elif len(t) > TAG_MAX_CHARS:
            problems.append(f'"{t}" has {len(t)} characters (limit {TAG_MAX_CHARS})')
        elif bad := _bad_tag_chars(t):
            problems.append(f'"{t}" contains {" ".join(bad)}')
        elif t[0] in "-'":
            problems.append(f'"{t}" starts with {t[0]}')
    if problems:
        return [Finding("tags", FAIL, f"Tags: {'; '.join(problems)}.")]
    if len({t.lower() for t in tags}) < len(tags):
        return [Finding("tags", WARN, "Tags: some are repeated.")]
    if len(tags) < TAGS_MAX:
        return [Finding("tags", WARN, f"Tags: {len(tags)} of {TAGS_MAX} used.")]
    return [Finding("tags", PASS, "All 13 tags are within Etsy's limits.")]


def clean_title(title: str) -> str:
    """Shorten to the limit at a word boundary instead of mid-word."""
    title = " ".join((title or "").split())
    if len(title) <= TITLE_MAX_CHARS:
        return title
    return title[:TITLE_MAX_CHARS + 1].rsplit(" ", 1)[0][:TITLE_MAX_CHARS].rstrip(" ,|-–:&")


def clean_tags(tags: list) -> list[str]:
    """Drop tags Etsy would refuse, rather than cutting them mid-word."""
    out: list[str] = []
    for t in tags or []:
        tag = " ".join(str(t).split())
        if (tag and len(tag) <= TAG_MAX_CHARS and not _bad_tag_chars(tag)
                and tag[0] not in "-'" and tag.lower() not in {o.lower() for o in out}):
            out.append(tag)
    return out[:TAGS_MAX]


# ── protected phrases ─────────────────────────────────────────────────────────

def words_of(text: str) -> list[str]:
    """Lowercase words, ignoring accents, punctuation and apostrophes."""
    flat = unicodedata.normalize("NFKD", text or "")
    flat = "".join(c for c in flat if not unicodedata.combining(c)).lower()
    return re.findall(r"[a-z0-9]+", re.sub(r"['’`]", "", flat))


def find_terms(text: str, terms: tuple[str, ...]) -> list[str]:
    haystack = f" {' '.join(words_of(text))} "
    return [t for t in terms if f" {' '.join(words_of(t))} " in haystack]


def check_protected_phrases(texts: dict[str, str]) -> list[Finding]:
    """texts maps a place ("title", "tags", "design") to the words found there."""
    def hits(terms: tuple[str, ...]) -> list[str]:
        return [f'"{t}" in the {place}' for place, text in texts.items()
                for t in find_terms(text, terms)]

    if blocked := hits(BLOCKED):
        return [Finding("protected_phrases", FAIL,
                        f"Likely trademark or copyrighted phrase: {', '.join(blocked)}.")]
    if maybe := hits(AMBIGUOUS):
        return [Finding("protected_phrases", WARN,
                        f"Also a brand name, check how it is used: {', '.join(maybe)}.")]
    return [Finding("protected_phrases", PASS,
                    "No phrase from the block list. This is not a trademark search.")]


# ── text in the image ─────────────────────────────────────────────────────────

_INTRO = re.compile(r"\b(?:reads|reading|text|typography)\s*:?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Expected:
    slogan: str          # must appear in the image
    labels: str = ""     # other quoted words, such as "a mug labeled 'COFFEE'"


def _quoted(prompt: str) -> list[tuple[int, str]]:
    """(position, text) of each outermost quotation. Handles quotes inside
    quotes and apostrophes: 'MY 'ACTIVE LISTENING' POSTURE', 'CAN'T STOP'."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(prompt):
        if ch not in "'\"“”‘’":
            continue
        before = i > 0 and prompt[i - 1].isalnum()
        after = i + 1 < len(prompt) and (prompt[i + 1].isalnum() or prompt[i + 1] in "'\"(#$")
        if before and i + 1 < len(prompt) and prompt[i + 1].isalnum():
            continue  # apostrophe
        if not before and after and (i == 0 or prompt[i - 1] in " (\n'\"“‘"):
            if depth == 0:
                start = i
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                out.append((start, prompt[start + 1:i]))
    return out


def expected_text(prompt: str, headline: str | None = None) -> Expected | None:
    """The words the image should show: the quoted text in the prompt, else the
    brief's headline. None when neither says."""
    prompt = prompt or ""
    quotes = [(at, q) for at, q in _quoted(prompt) if words_of(q)]
    if not quotes:
        headline = (headline or "").strip()
        return Expected(headline) if headline else None
    slogans = ([q for q in quotes if _INTRO.search(prompt[:q[0]])]
               or [max(quotes, key=lambda q: len(q[1]))])
    return Expected(" / ".join(q for _, q in slogans),
                    " / ".join(q for at, q in quotes if (at, q) not in slogans))


def check_image_text(expected: Expected | None, seen: str) -> list[Finding]:
    if not expected:
        return [Finding("image_text", WARN,
                        f'The intended slogan is unknown. The image reads: "{seen}".')]
    slogan, labels, got = words_of(expected.slogan), words_of(expected.labels), words_of(seen)
    extra = [w for w in dict.fromkeys(got) if w not in slogan + labels]
    # Compare without spaces too, so "work out" read as "workout" is no failure.
    joined = "".join(got)
    missing = ([] if "".join(slogan) in joined else
               [w for w in dict.fromkeys(slogan) if slogan.count(w) > got.count(w)])
    absent = [w for w in dict.fromkeys(labels) if w not in got and w not in joined]
    misspelled = [f'"{near[0]}" should be "{w}"' for w in absent
                  if len(w) > 3 and (near := difflib.get_close_matches(w, extra, 1, 0.75))]
    if missing or misspelled:
        detail = f" ({', '.join(misspelled)})" if misspelled else ""
        want = " / ".join(t for t in (expected.slogan, expected.labels) if t)
        return [Finding("image_text", FAIL,
                        f'The image text looks wrong{detail}. Expected "{want}", image reads "{seen}".')]
    notes = ([f"has extra words: {', '.join(extra)}"] if extra else []) + (
        [f"does not show: {', '.join(absent)}"] if absent else [])
    if notes:
        return [Finding("image_text", WARN, f"The image {' and '.join(notes)}.")]
    return [Finding("image_text", PASS, "The image text matches the slogan.")]


# ── print quality ─────────────────────────────────────────────────────────────

def check_image_file(data: bytes, *, print_width_in: float, colors: list[str]) -> list[Finding]:
    """print_width_in is the width of the printed design on the shirt."""
    from PIL import Image, UnidentifiedImageError

    try:
        img = Image.open(io.BytesIO(data))
        fmt = img.format
        img.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return [Finding("image_file", FAIL, "The image file can't be opened.")]

    if fmt not in ("PNG", "JPEG"):
        file_finding = Finding("image_file", FAIL, f"The image is {fmt}; Printify needs PNG or JPEG.")
    elif len(data) > MAX_IMAGE_BYTES:
        file_finding = Finding("image_file", FAIL, "The image is over Printify's 100 MB limit.")
    else:
        file_finding = Finding("image_file", PASS, f"{fmt}, {img.width} x {img.height} pixels.")

    dpi = round(img.width / print_width_in)
    size = f"{img.width} pixels across {print_width_in:g} inches is {dpi} DPI"
    if dpi < MIN_DPI:
        res = Finding("resolution", FAIL, f"Too low to print well: {size}.")
    elif dpi < RECOMMENDED_DPI:
        res = Finding("resolution", WARN, f"May print soft: {size}. Printify recommends {RECOMMENDED_DPI}.")
    else:
        res = Finding("resolution", PASS, f"{size}.")

    alpha = img.convert("RGBA").getchannel("A")
    hist = alpha.histogram()
    clear = sum(hist[:16]) / (img.width * img.height)
    dark = [c.strip() for c in colors if c.strip() and c.strip().lower() != "white"]
    if clear > 0.995:
        bg = Finding("transparency", FAIL, "The image is blank.")
    elif clear >= 0.01:
        bg = Finding("transparency", PASS, "The background is transparent.")
    elif dark:
        bg = Finding("transparency", FAIL,
                     "The background is not transparent, so it prints as a solid box on "
                     f"{', '.join(dark)} shirts.")
    else:
        bg = Finding("transparency", WARN,
                     "The background is not transparent. A box may show on white shirts.")
    return [file_finding, res, bg]


def check_shirt_colors(wanted: list[str], readable: list[str]) -> list[Finding]:
    hidden = [c.strip() for c in wanted if c.strip() and c.strip() not in readable]
    if not readable:
        return [Finding("shirt_colors", FAIL,
                        f"The design can't be seen on any shirt color ({', '.join(hidden)}).")]
    if hidden:
        return [Finding("shirt_colors", WARN,
                        f"Sold on {', '.join(readable)} only. The design can't be seen on "
                        f"{', '.join(hidden)}.")]
    return [Finding("shirt_colors", PASS, "The design can be seen on every shirt color.")]
