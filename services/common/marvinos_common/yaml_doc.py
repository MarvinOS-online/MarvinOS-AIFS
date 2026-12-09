from __future__ import annotations

import re
from dataclasses import dataclass, field


SECTION_RE = re.compile(r"^\[\[section:([^\]]+)\]\]\s*$", re.MULTILINE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-\.]{1,63}")
_LINE_RE = re.compile(
    r"^-\s*subjects:\s*\[(?P<subjects>[^\]]*)\]\s*\|\s*kind:\s*(?P<kind>[a-zA-Z0-9_\-]+)\s*\|\s*text:\s*(?P<text>.+)\s*$"
)
_LLM_LINE_RE = re.compile(
    r"^line:\s*subjects=\s*\[(?P<subjects>[^\]]*)\]\s*\|\s*kind\s*=\s*(?P<kind>[a-zA-Z0-9_\-]+)\s*\|\s*text\s*=\s*(?P<text>.+)\s*$",
    re.IGNORECASE,
)

_STOP = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "for",
        "from",
        "with",
        "is",
        "are",
        "was",
        "were",
        "be",
        "who",
        "what",
        "when",
        "where",
        "why",
        "how",
        "about",
        "please",
        "tell",
        "me",
        "my",
        "your",
        "have",
        "has",
        "had",
        "does",
        "did",
        "can",
        "could",
        "would",
        "should",
    }
)

_INTENT_KIND = {
    "skill": {"skill", "skills"},
    "role": {"role", "roles", "title", "titles", "job", "jobs"},
    "location": {
        "where",
        "location",
        "locations",
        "live",
        "lives",
        "living",
        "based",
        "address",
        "addresses",
        "located",
        "locate",
        "city",
        "town",
        "hometown",
        "reside",
        "resides",
        "residence",
        "home",
    },
    "org": {"company", "companies", "org", "orgs", "employer", "employers", "worked"},
    "date": {"when", "date", "dates", "year", "years"},
    "fact": set(),
}

# Filename cues: vendor bills often mis-attribute the issuer's HQ as the person.
_VENDOR_DOC_NAME_RE = re.compile(
    r"(?:invoice|receipt|billing|statement|1password|stripe|kubra|utility|ez-?pay|"
    r"\bbill\b|vzbill|verizon|comcast|pego|pgw|kubra)",
    re.IGNORECASE,
)
_RESUME_DOC_NAME_RE = re.compile(
    r"(?:resume|cv|curriculum|cover[\s._-]?letter|vitae)",
    re.IGNORECASE,
)
# Contact-header style places: "Philadelphia, PA" / "Norristown, PA | Remote"
_US_CITY_STATE_RE = re.compile(
    r"\b([A-Z][A-Za-z][A-Za-z .'-]{0,36}),\s*([A-Z]{2})\b"
)
# Resume job/school stretches with an explicit date range in the same span.
_JOB_DATE_RANGE_RE = re.compile(
    r"(?P<head>.{8,180}?)\s+"
    r"(?P<start>(?:0?[1-9]|1[0-2])\s*[/\-]\s*(?:19|20)\d{2}|(?:19|20)\d{2})"
    r"\s*[–\-—to]+\s*"
    r"(?P<end>Present|(?:0?[1-9]|1[0-2])\s*[/\-]\s*(?:19|20)\d{2}|(?:19|20)\d{2})",
    re.IGNORECASE,
)
# Company — Place Title MM/YYYY – Present|MM/YYYY (common resume layout).
_EMPLOYMENT_LINE_RE = re.compile(
    r"(?P<org>[A-Z][A-Za-z0-9][A-Za-z0-9 .,&'()\/+-]{1,60}?)"
    r"\s+[—–-]\s+"
    r"(?P<place>[A-Z][^0-9\n]{2,48}?)\s+"
    r"(?P<title>(?:Founder|Co-Founder|Owner|Principal|Senior|Staff|Lead|SRE|"
    r"Systems|Application|Software|DevOps|Digital|IT|Manager|Engineer|"
    r"Administrator|Director|Consultant|Contractor|Intern|Analyst)"
    r"[^0-9\n]{0,90}?)\s+"
    r"(?P<start>(?:0?[1-9]|1[0-2])\s*[/\-]\s*(?:19|20)\d{2}|(?:19|20)\d{2})"
    r"\s*[–\-—]\s*"
    r"(?P<end>Present|(?:0?[1-9]|1[0-2])\s*[/\-]\s*(?:19|20)\d{2}|(?:19|20)\d{2})",
    re.IGNORECASE,
)
_ORG_SUFFIXES = frozenset(
    {
        "inc",
        "inc.",
        "llc",
        "ltd",
        "ltd.",
        "corp",
        "corp.",
        "university",
        "college",
        "technologies",
        "media",
        "communications",
        "group",
        "labs",
        "lab",
        "devops",
        "systems",
        "software",
        "consulting",
        "solutions",
        "partners",
        "company",
        "co",
        "co.",
    }
)


def _clean_org_name(org: str) -> str:
    org = re.split(r"\.\s+", (org or "").strip(" ,;"))[-1].strip(" ,;")
    org = re.sub(
        r"^(?:and|with|including|for|in|on|the|a|an)\s+",
        "",
        org,
        flags=re.IGNORECASE,
    )
    if "," in org:
        org = org.split(",")[-1].strip()
    # Peel trailing parenthetical so "Comcast (via NCS Technologies)" stays intact.
    paren = ""
    pm = re.search(r"(\s*\([^)]+\))\s*$", org)
    if pm:
        paren = pm.group(1)
        org = org[: pm.start()].rstrip()
    bits = org.split()
    if not bits:
        return (org + paren).strip(" ,;")
    last = bits[-1].lower()
    if last in _ORG_SUFFIXES:
        # "Downtown DevOps", "Tamman Inc", "Princeton University"
        take = 2 if len(bits) >= 2 else 1
        if take == 2 and bits[-2].lower() in {"of", "and", "the"}:
            take = 3 if len(bits) >= 3 else 2
        org = " ".join(bits[-take:])
    elif len(bits) > 2:
        # Single-token companies: ReminderMedia / Comcast
        org = bits[-1]
    return (org + paren).strip(" ,;")
_BARE_DATE_RE = re.compile(
    r"^\s*(?:"
    r"(?:19|20)\d{2}"
    r"|(?:0?[1-9]|1[0-2])[./\-](?:0?[1-9]|[12]\d|3[01])[./\-](?:19|20)\d{2}"
    r"|(?:19|20)\d{2}[./\-](?:0?[1-9]|1[0-2])[./\-](?:0?[1-9]|[12]\d|3[01])"
    r"|(?:0?[1-9]|1[0-2])\.(?:0?[1-9]|[12]\d|3[01])\.(?:19|20)\d{2}"
    r")\s*$"
)
_US_STATE_ABBR = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
        "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
        "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
        "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
        "WI", "WY", "DC",
    }
)
_VENDOR_LOCATION_TEXT_RE = re.compile(
    r"(?i)\b(?:invoice|receipt|bill\s*to|shipped|agilebits|1password|yonge|"
    r"thanks for your payment|teams starter|visa ending)\b"
)
_BAD_CITY_TOKEN_RE = re.compile(
    r"(?i)\b(?:resume|engineer|devops|sre|llm|cuda|ci|cd|skills?|summary|"
    r"experience|automation|platform|infrastructure|remote|principal|"
    r"senior|junior|staff|lead|founder|owner|operator|finops)\b"
)


@dataclass
class YamlSection:
    section_id: str
    body: str

    @property
    def preview(self) -> str:
        text = " ".join(self.body.split())
        return text[:220] + ("…" if len(text) > 220 else "")


@dataclass
class FactLine:
    subjects: list[str] = field(default_factory=list)
    kind: str = "fact"
    text: str = ""

    def to_yaml(self) -> str:
        subs = ", ".join(self.subjects)
        return f"- subjects: [{subs}] | kind: {self.kind} | text: {self.text}"

    @property
    def subject_tokens(self) -> set[str]:
        toks: set[str] = set()
        for sub in self.subjects:
            for part in _TOKEN_RE.findall(sub.lower()):
                t = part.strip("._-")
                if len(t) >= 2 and t not in _STOP:
                    toks.add(t)
        return toks


def query_tokens(query: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in _TOKEN_RE.findall(query or ""):
        tok = part.lower().strip("._-")
        if len(tok) < 2 or tok in _STOP or tok in seen:
            continue
        seen.add(tok)
        out.append(tok)
    return out[:16]


def split_yaml_sections(yaml_text: str) -> list[YamlSection]:
    """Split a document YAML blob into [[section:id]] parts."""
    text = (yaml_text or "").strip()
    if not text:
        return []
    matches = list(SECTION_RE.finditer(text))
    if not matches:
        return [YamlSection(section_id="identity", body=text)]

    sections: list[YamlSection] = []
    head = text[: matches[0].start()].strip()
    if head:
        sections.append(YamlSection(section_id="identity", body=head))
    for i, match in enumerate(matches):
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        sections.append(YamlSection(section_id=match.group(1).strip(), body=body))
    return sections


def parse_fact_lines_from_section(body: str) -> list[FactLine]:
    lines: list[FactLine] = []
    for raw in (body or "").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        m = _LINE_RE.match(raw) or _LLM_LINE_RE.match(raw)
        if not m:
            continue
        subjects = [
            s.strip()
            for s in m.group("subjects").split(",")
            if s.strip()
        ]
        kind = (m.group("kind") or "fact").strip().lower()
        text = (m.group("text") or "").strip()
        if not subjects or not text:
            continue
        lines.append(FactLine(subjects=subjects, kind=kind, text=text))
    return lines


def parse_fact_lines(yaml_text: str) -> list[FactLine]:
    """Parse attributed lines from [[section:lines]] or legacy LLM line: rows anywhere."""
    sections = split_yaml_sections(yaml_text)
    lines: list[FactLine] = []
    for sec in sections:
        if sec.section_id == "lines" or sec.section_id.startswith("subject:"):
            lines.extend(parse_fact_lines_from_section(sec.body))
    if lines:
        return lines
    # Fallback: scan whole card for line: / - subjects: rows
    return parse_fact_lines_from_section(yaml_text)


def parse_llm_attributed_output(raw: str) -> tuple[list[str], list[FactLine], dict[str, str]]:
    """Parse fact_card.txt LLM output into subjects, lines, and meta fields."""
    meta: dict[str, str] = {}
    subjects: list[str] = []
    lines: list[FactLine] = []
    for row in (raw or "").splitlines():
        row = row.strip()
        if not row:
            continue
        m = _LLM_LINE_RE.match(row) or _LINE_RE.match(row)
        if m:
            subs = [s.strip() for s in m.group("subjects").split(",") if s.strip()]
            kind = (m.group("kind") or "fact").strip().lower()
            text = (m.group("text") or "").strip()
            if subs and text:
                lines.append(FactLine(subjects=subs, kind=kind, text=text))
            continue
        if ":" not in row:
            continue
        key, value = row.split(":", 1)
        key = key.strip().lower().replace(" ", "_")
        value = value.strip()
        if key in {"subjects", "keywords", "document_date", "summary"}:
            meta[key] = value
            if key == "subjects":
                subjects = [s.strip() for s in value.split(",") if s.strip()]
    return subjects, lines, meta


def format_fact_line(subjects: list[str], kind: str, text: str) -> str:
    return FactLine(subjects=subjects, kind=kind, text=text).to_yaml()


def is_bare_date_text(text: str) -> bool:
    """True when text is only a year / calendar stamp with no event wording."""
    return bool(_BARE_DATE_RE.match((text or "").strip()))


def normalize_date_stamp(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip().lower())


def is_document_revision_date_line(
    line: FactLine, document_date: str | None = None
) -> bool:
    """Detect orphan kind=date lines that just restate the document stamp."""
    if line.kind != "date":
        return False
    text = (line.text or "").strip()
    if not text:
        return True
    if is_bare_date_text(text):
        return True
    doc = (document_date or "").strip()
    if doc and normalize_date_stamp(text) == normalize_date_stamp(doc):
        return True
    return False


def extract_dated_role_lines(
    yaml_text: str,
    *,
    subjects: list[str] | None = None,
    limit: int = 12,
) -> list[FactLine]:
    """Pull employer/role stretches that already include a date range.

    Fact cards often leave job date ranges only in chunk text while role lines
    omit them. For timelines we need the date attached to the same claim.
    """
    if not yaml_text:
        return []
    keep: list[str] = []
    for raw in str(yaml_text).splitlines():
        low = raw.strip().lower()
        if low.startswith("[[section:"):
            continue
        if low.startswith(
            (
                "path:",
                "filename:",
                "fact_card_version:",
                "modified_time:",
                "document_date:",
                "content_type:",
                "segment_count:",
                "subjects:",
                "keywords:",
                "summary:",
            )
        ):
            continue
        if low.startswith("- subjects:") or low.startswith("line:"):
            # Prefer mining prose/chunks; structured lines are handled elsewhere.
            continue
        keep.append(raw)
    blob = re.sub(r"\[\[section:[^\]]+\]\]", " ", "\n".join(keep))
    blob = re.sub(r"\s+", " ", blob)
    subs = [s for s in (subjects or []) if s][:3] or ["document"]
    out: list[FactLine] = []
    seen: set[str] = set()

    def _add(text: str) -> bool:
        key = text.lower()
        if key in seen or len(text) < 12:
            return False
        seen.add(key)
        out.append(FactLine(subjects=list(subs), kind="role", text=text))
        return len(out) >= limit

    # Preferred: Company — Place Title (start–end)
    for match in _EMPLOYMENT_LINE_RE.finditer(blob):
        org = _clean_org_name(match.group("org") or "")
        place = re.sub(r"\s+", " ", (match.group("place") or "").strip(" ,;"))
        title = re.sub(r"\s+", " ", (match.group("title") or "").strip(" ,;"))
        start = re.sub(r"\s+", "", match.group("start") or "")
        end = re.sub(r"\s+", "", match.group("end") or "")
        if not org or not title:
            continue
        text = f"{org} — {place} {title} ({start}–{end})"
        if _add(text):
            return out

    # Fallback: any prose window ending in a date range.
    if len(out) < max(3, limit // 2):
        for match in _JOB_DATE_RANGE_RE.finditer(blob):
            start = re.sub(r"\s+", "", match.group("start") or "")
            end = re.sub(r"\s+", "", match.group("end") or "")
            window = blob[max(0, match.start("start") - 150) : match.start("start")]
            window = re.sub(r"\s+", " ", window).strip()
            window = re.split(
                r"(?:Present|(?:0?[1-9]|1[0-2])\s*[/\-]\s*(?:19|20)\d{2}|(?:19|20)\d{2})\s+",
                window,
                flags=re.IGNORECASE,
            )[-1]
            dash = max(window.rfind(" — "), window.rfind(" – "), window.rfind(" - "))
            if dash >= 0:
                left = _clean_org_name(window[:dash])
                head = f"{left}{window[dash:]}".strip(" -–—|,;•●")
            else:
                cut = max(window.rfind(". "), window.rfind("● "), window.rfind("• "))
                head = window[cut + 2 if cut >= 0 else 0 :].strip(" -–—|,;•●")
            if not head or len(head) < 8:
                continue
            if _add(f"{head} ({start}–{end})"):
                break
    return out


def intent_kinds(query: str) -> set[str]:
    """Detect preferred fact kinds from the raw question.

    Cue words like ``where`` / ``address`` are matched on the raw query so
    stopword filtering in ``query_tokens`` does not hide location intent.
    """
    raw_toks = {
        p.lower().strip("._-")
        for p in _TOKEN_RE.findall(query or "")
        if len(p) >= 2
    }
    kinds: set[str] = set()
    for kind, words in _INTENT_KIND.items():
        if raw_toks & words:
            kinds.add(kind)
    return kinds


def looks_like_resume_doc(filename: str | None, path: str | None = None) -> bool:
    blob = f"{filename or ''} {path or ''}"
    return bool(_RESUME_DOC_NAME_RE.search(blob))


def looks_like_vendor_doc(filename: str | None, path: str | None = None) -> bool:
    blob = f"{filename or ''} {path or ''}"
    return bool(_VENDOR_DOC_NAME_RE.search(blob))


def is_vendor_location_text(text: str) -> bool:
    """True when a location line looks like a vendor HQ / billing header."""
    return bool(_VENDOR_LOCATION_TEXT_RE.search(text or ""))


def extract_resume_header_locations(yaml_text: str, *, limit: int = 2) -> list[str]:
    """Pull City, ST contact-header places from the top of a resume fact card.

    Only scans the early body so employer cities lower in the resume do not
    drown the person's contact header (e.g. Philadelphia / Norristown).
    """
    if not yaml_text:
        return []
    # Prefer chunk/body after identity; skip path lines.
    keep: list[str] = []
    for line in str(yaml_text).splitlines():
        low = line.strip().lower()
        if low.startswith("path:") or low.startswith("filename:"):
            continue
        keep.append(line)
    blob = "\n".join(keep)
    # Contact header is almost always in the first screen of text.
    header = blob[:2800]
    out: list[str] = []
    seen: set[str] = set()
    def _normalize_city(raw: str) -> str | None:
        city = (raw or "").strip(" ,")
        if not city or any(ch.isdigit() for ch in city):
            return None
        if city.isupper() and len(city) > 12:
            return None
        words = [w for w in re.split(r"\s+", city) if w]
        if not words:
            return None
        # Glued PDF: "VincentPhiladelphia" / "KingofPrussia"
        if len(words) == 1 and re.search(r"[a-z][A-Z]", words[0]):
            glued = re.findall(r"[A-Z][a-z]+", words[0])
            if len(glued) >= 2 and glued[0].lower() == "king" and glued[-1].lower() == "prussia":
                return "King of Prussia"
            if glued:
                return glued[-1]
            return None
        # "FinOps Automation Norristown" / "Principal DevOps Engineer Philadelphia"
        # → drop title/skill prefixes; keep trailing place name.
        while words and _BAD_CITY_TOKEN_RE.search(words[0]):
            words = words[1:]
        if not words:
            return None
        if words[-1][:1].islower():
            return None
        if _BAD_CITY_TOKEN_RE.search(" ".join(words)) or len(words) > 4:
            if len(words) >= 3 and words[-2].lower() == "of":
                words = words[-3:]
            elif len(words) >= 2 and words[-2].lower() in {"mt", "mount", "st", "saint", "fort"}:
                words = words[-2:]
            else:
                words = words[-1:]
            if _BAD_CITY_TOKEN_RE.search(" ".join(words)):
                return None
        return " ".join(words)

    for match in _US_CITY_STATE_RE.finditer(header):
        state = match.group(2).strip().upper()
        if state not in _US_STATE_ABBR:
            continue
        city = _normalize_city(match.group(1))
        if not city:
            continue
        phrase = f"{city}, {state}"
        key = phrase.lower()
        if key in seen:
            continue
        # Drop substring cities once a longer form exists (Prussia vs King of Prussia).
        if any(key in s or s in key for s in seen):
            longer = True
            for s in list(seen):
                if key != s and (key in s or s in key):
                    if len(key) < len(s):
                        longer = False
                    else:
                        seen.discard(s)
                        out[:] = [p for p in out if p.lower() != s]
            if not longer:
                continue
        seen.add(key)
        out.append(phrase)
        if len(out) >= limit:
            break
    return out


def synthesize_location_lines(
    yaml_text: str,
    *,
    filename: str | None = None,
    path: str | None = None,
    subject_names: list[str] | None = None,
) -> list[FactLine]:
    """Build location FactLines from resume headers when structured lines are missing."""
    if looks_like_vendor_doc(filename, path):
        return []
    if not looks_like_resume_doc(filename, path):
        # Still allow when the card body looks like a resume contact header.
        if "resume" not in (yaml_text or "").lower()[:800]:
            return []
    places = extract_resume_header_locations(yaml_text)
    if not places:
        return []
    subjects = [s for s in (subject_names or []) if s and s.strip()]
    if not subjects:
        # Fall back to identity subjects line.
        for line in (yaml_text or "").splitlines():
            if line.strip().lower().startswith("subjects:"):
                _, _, rest = line.partition(":")
                subjects = [s.strip() for s in rest.split(",") if s.strip()]
                break
    if not subjects:
        subjects = ["document"]
    return [
        FactLine(subjects=subjects[:3], kind="location", text=place)
        for place in places
    ]


def line_matches_subject(line: FactLine, subject_tokens: list[str]) -> bool:
    if not subject_tokens:
        return True
    line_toks = line.subject_tokens
    if not line_toks:
        return False
    # Require all subject tokens to appear across the line's subject names,
    # OR (for multi-token subjects) at least 2 overlapping tokens.
    hits = sum(1 for t in subject_tokens if t in line_toks)
    if len(subject_tokens) >= 2:
        return hits >= min(2, len(subject_tokens))
    return hits >= 1


def _text_covers_subject_tokens(text: str, subject_tokens: list[str]) -> bool:
    """True when subject tokens appear in free text (order-insensitive)."""
    toks = [t.lower() for t in subject_tokens if t and len(t) >= 2]
    if not toks:
        return False
    words = set(_TOKEN_RE.findall((text or "").lower()))
    # Also allow hyphen/dot compounds: john-c-vincent → john, c, vincent
    for part in re.findall(r"[a-z0-9]+", (text or "").lower()):
        words.add(part)
    if len(toks) >= 2:
        return sum(1 for t in toks if t in words) >= min(2, len(toks))
    return toks[0] in words


def extract_subject_mention_lines(
    yaml_text: str,
    subject_tokens: list[str],
    *,
    max_lines: int = 8,
) -> list[FactLine]:
    """Pull only sentences/snippets that mention the asked subject.

    Used when a document matched via keywords (e.g. employer ``John C. Vincent
    Photography`` on someone else's resume) but attributed lines are about a
    different primary person — never dump that person's whole bio.
    """
    toks = [t for t in subject_tokens if t and len(t) >= 2]
    if not yaml_text or not toks:
        return []
    # Prefer chunk bodies; fall back to full card minus path/filename noise.
    sections = split_yaml_sections(yaml_text)
    blobs: list[str] = []
    for sec in sections:
        if sec.section_id.startswith("chunk") or sec.section_id in {
            "lines",
            "facts",
            "entities",
        }:
            blobs.append(sec.body)
    if not blobs:
        keep = []
        for line in yaml_text.splitlines():
            low = line.strip().lower()
            if low.startswith(("path:", "filename:", "fact_card_version:")):
                continue
            keep.append(line)
        blobs.append("\n".join(keep))

    # Build a display subject from tokens (Title Case).
    label = " ".join(t[:1].upper() + t[1:] for t in toks)
    out: list[FactLine] = []
    seen: set[str] = set()

    def _tighten(text: str) -> str:
        """Normalize whitespace only — keep the full fragment for diagnosis."""
        return " ".join((text or "").split()).strip(" -–—|\t")

    def _consider(text: str) -> bool:
        text = _tighten(text)
        if len(text) < 12:
            return False
        if not _text_covers_subject_tokens(text, toks):
            return False
        if text.lower().startswith(("path:", "filename:", "subjects:")):
            return False
        key = text.lower()
        if key in seen:
            return False
        # Drop near-duplicates (one fragment subset of another).
        for prev in list(seen):
            if key in prev or prev in key:
                if len(key) < len(prev):
                    return False
                seen.discard(prev)
                out[:] = [ln for ln in out if ln.text.lower() != prev]
        seen.add(key)
        out.append(FactLine(subjects=[label], kind="fact", text=text))
        return True

    for blob in blobs:
        # Split on newlines/bullets; only split sentences after lowercase/digit
        # so "John C. Vincent" is not torn apart at the middle initial.
        parts = re.split(
            r"(?<=[a-z0-9][.!?])\s+|\n+|•|\u2022",
            blob,
        )
        parts = [p for p in parts if (p or "").strip()]
        for i, part in enumerate(parts):
            if _consider(part):
                if len(out) >= max_lines:
                    return out
                continue
            # Rejoin with next fragment when an initial split still slipped through.
            if i + 1 < len(parts):
                if _consider(f"{part} {parts[i + 1]}"):
                    if len(out) >= max_lines:
                        return out
    return out


def score_fact_line(
    line: FactLine,
    subject_tokens: list[str],
    preferred_kinds: set[str],
    *,
    filename: str | None = None,
    path: str | None = None,
) -> float:
    score = 0.0
    line_toks = line.subject_tokens
    score += sum(1.0 for t in subject_tokens if t in line_toks)
    if preferred_kinds and line.kind in preferred_kinds:
        score += 1.5
    elif line.kind == "fact":
        score += 0.35
    elif line.kind in {"skill", "role"}:
        score += 0.5
    # Roles that already carry their own date range are timeline gold.
    if line.kind in {"role", "fact", "date"} and _JOB_DATE_RANGE_RE.search(line.text or ""):
        score += 2.0
    if line.kind == "date" and is_bare_date_text(line.text or ""):
        score -= 4.0
    # Personal contact addresses on resumes beat vendor HQ mis-attributions.
    if line.kind in {"location", "address"}:
        if looks_like_resume_doc(filename, path):
            score += 2.0
        if looks_like_vendor_doc(filename, path) or is_vendor_location_text(line.text):
            score -= 3.0
        # Prefer clean "City, ST" over lines that also dump phone/email.
        if re.search(r"\d{3}[-.\s]?\d{3}[-.\s]?\d{4}|@", line.text or ""):
            score -= 1.0
        if re.fullmatch(r"[A-Za-z .'-]+,\s*[A-Z]{2}", (line.text or "").strip()):
            score += 1.0
    return score


def _identity_document_date(yaml_text: str) -> str | None:
    for raw in (yaml_text or "").splitlines():
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        if key.strip().lower() == "document_date":
            value = value.strip()
            return value or None
    return None


def _identity_subjects(yaml_text: str) -> list[str]:
    for raw in (yaml_text or "").splitlines():
        if ":" not in raw:
            continue
        key, value = raw.split(":", 1)
        if key.strip().lower() == "subjects":
            return [s.strip() for s in value.split(",") if s.strip()][:6]
    return []


def select_attributed_lines(
    yaml_text: str,
    query: str,
    *,
    subject_tokens: list[str] | None = None,
    max_lines: int = 80,
    max_chars: int = 6000,
    filename: str | None = None,
    path: str | None = None,
    document_date: str | None = None,
) -> tuple[list[FactLine], list[str]]:
    """Return attributed lines matching the question subject, ranked for packing."""
    tokens = subject_tokens if subject_tokens is not None else query_tokens(query)
    preferred = intent_kinds(query)
    lines = parse_fact_lines(yaml_text)
    doc_date = document_date or _identity_document_date(yaml_text)
    # Drop orphan revision stamps attributed as person events.
    lines = [
        ln for ln in lines if not is_document_revision_date_line(ln, doc_date)
    ]
    # Resumes often bury City, ST in the header without a kind=location line.
    existing_loc = {
        (ln.text or "").strip().lower()
        for ln in lines
        if ln.kind in {"location", "address"}
    }
    for syn in synthesize_location_lines(yaml_text, filename=filename, path=path):
        if (syn.text or "").strip().lower() in existing_loc:
            continue
        lines.append(syn)
        existing_loc.add((syn.text or "").strip().lower())

    # Pull job/school stretches that already carry their own date ranges.
    existing_text = {(ln.text or "").strip().lower() for ln in lines}
    subject_names = _identity_subjects(yaml_text)
    for syn in extract_dated_role_lines(
        yaml_text, subjects=subject_names, limit=14
    ):
        key = (syn.text or "").strip().lower()
        if key in existing_text:
            continue
        # Skip if an existing role already embeds the same range.
        range_hit = False
        for prior in existing_text:
            if syn.text and syn.text.split("(")[-1].rstrip(")").lower() in prior:
                range_hit = True
                break
        if range_hit:
            continue
        lines.append(syn)
        existing_text.add(key)

    if not lines:
        return [], []

    matched = [ln for ln in lines if line_matches_subject(ln, tokens)]
    if not matched and tokens:
        # Soft fallback: subject token overlap on attributed subjects only
        # (never match via unrelated docs that merely mention the name in text).
        soft: list[FactLine] = []
        for ln in lines:
            hits = sum(1 for t in tokens if t in ln.subject_tokens)
            need = min(2, len(tokens)) if len(tokens) >= 2 else 1
            if hits >= need:
                soft.append(ln)
        matched = soft
    if not matched and tokens:
        # Doc matched search via keywords (employer/brand mention) but lines are
        # about someone else — keep only snippets that name the asked subject.
        matched = extract_subject_mention_lines(
            yaml_text, tokens, max_lines=min(8, max_lines)
        )
    if not matched:
        # No subject-relevant content: omit (callers must not dump the whole card).
        if tokens:
            return [], []
        matched = lines[: min(12, len(lines))]

    # Drop synthesized locations attributed to a different primary person.
    if tokens:
        matched = [
            ln
            for ln in matched
            if ln.kind not in {"location", "address"} or line_matches_subject(ln, tokens)
            or _text_covers_subject_tokens(ln.text, tokens)
        ]

    # Drop vendor HQ location lines on invoices/receipts (and vendor-looking text).
    cleaned: list[FactLine] = []
    for ln in matched:
        if ln.kind in {"location", "address"} and (
            looks_like_vendor_doc(filename, path) or is_vendor_location_text(ln.text)
        ):
            continue
        cleaned.append(ln)
    if cleaned:
        matched = cleaned

    ranked = sorted(
        matched,
        key=lambda ln: (
            -score_fact_line(
                ln, tokens, preferred, filename=filename, path=path
            ),
            ln.kind,
            ln.text.lower(),
        ),
    )

    # Prefer preferred kinds first when present, but keep facts too.
    # Timeline questions: keep dated role lines ahead of undated abstracts.
    if preferred:
        preferred_lines = [ln for ln in ranked if ln.kind in preferred or ln.kind == "fact"]
        if "date" in preferred:
            dated_roles = [
                ln
                for ln in ranked
                if ln.kind == "role" and _JOB_DATE_RANGE_RE.search(ln.text or "")
            ]
            preferred_lines = dated_roles + [
                ln for ln in preferred_lines if ln not in dated_roles
            ]
        other = [ln for ln in ranked if ln not in preferred_lines]
        ranked = preferred_lines + other

    out: list[FactLine] = []
    seen: set[str] = set()
    total = 0
    for ln in ranked:
        key = f"{ln.kind}|{ln.text.lower()}"
        if key in seen:
            continue
        row = ln.to_yaml()
        if total and total + len(row) + 1 > max_chars:
            break
        seen.add(key)
        out.append(ln)
        total += len(row) + 1
        if len(out) >= max_lines:
            break
    return out, [ln.to_yaml() for ln in out]


# Kinds that are typically singular per subject (newer text replaces older).
# Note: "date" / "role" are intentionally NOT singular — people have many dated
# jobs and events; collapsing them wrecks timelines.
_SINGULAR_KINDS = frozenset(
    {
        "title",
        "email",
        "phone",
        "location",
        "status",
        "address",
        "name",
    }
)
_GENERIC_SUBJECTS = frozenset(
    {"document", "file", "image", "photo", "unknown", "untitled", ""}
)


@dataclass
class DatedFact:
    """Attributed fact line tagged with source document recency."""

    line: FactLine
    path: str
    filename: str
    document_date: str | None = None
    modified_time: str | None = None
    content_text: str | None = None

    @property
    def recency(self) -> tuple:
        # Max of document_date, mtime, and in-body dates — a CV whose Word
        # "document date" is 2019 but was rewritten in 2026 must beat a 12/2025
        # export that still says Downtown–Present.
        return fact_recency_key(
            self.document_date,
            self.modified_time,
            self.content_text,
        )


def _sortable_timestamp(value: str | None) -> str:
    """Normalize assorted date strings to a zero-padded sortable form.

    Higher lexicographic value ≈ newer. Returns '' when unusable.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in {"unknown", "none", "null", "0"} or raw.startswith("1900"):
        return ""
    # ISO datetime / date
    m = re.match(
        r"^(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{2}):(\d{2})(?::(\d{2}))?)?",
        raw,
    )
    if m:
        y, mo, d = m.group(1), m.group(2), m.group(3)
        hh, mm, ss = m.group(4) or "00", m.group(5) or "00", m.group(6) or "00"
        return f"{y}-{mo}-{d}T{hh}:{mm}:{ss}"
    # 12.28.2025 / 12/28/2025 / 12-28-2025
    m = re.match(r"^(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})\b", raw)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y}-{mo:02d}-{d:02d}T00:00:00"
    # 2025.12.28 / 2025/12/28
    m = re.match(r"^(\d{4})[./\-](\d{1,2})[./\-](\d{1,2})\b", raw)
    if m:
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y}-{mo:02d}-{d:02d}T00:00:00"
    # Month DD, YYYY
    m = re.match(
        r"^(January|February|March|April|May|June|July|August|September|"
        r"October|November|December)\s+(\d{1,2}),?\s+(\d{4})\b",
        raw,
        re.IGNORECASE,
    )
    if m:
        months = {
            "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
            "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
            "november": 11, "december": 12,
        }
        mo = months[m.group(1).lower()]
        d, y = int(m.group(2)), m.group(3)
        return f"{y}-{mo:02d}-{d:02d}T00:00:00"
    # Year only
    m = re.match(r"^(\d{4})\b", raw)
    if m:
        y = m.group(1)
        if y != "1900":
            return f"{y}-01-01T00:00:00"
    return ""


def fact_recency_key(
    document_date: str | None,
    modified_time: str | None,
    content_text: str | None = None,
) -> tuple:
    """Sortable recency; higher tuple is newer.

    Uses the later of document_date, filesystem mtime, and concrete dates in
    body text. A resume with an old embedded ``document_date`` (Word metadata)
    but a recent rewrite must outrank a dated export that still lists a
    ``…–Present`` role.
    """
    stamp = freshness_stamp(document_date, modified_time, content_text)
    return (stamp,)


# Years/dates embedded in body text (roles, forms, notes). Ignore ancient years.
_CONTENT_ISO_DATE_RE = re.compile(
    r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})(?:[T\s]\d{2}:\d{2}(?::\d{2})?)?\b"
)
_CONTENT_US_DATE_RE = re.compile(
    r"\b(\d{1,2})[./\-](\d{1,2})[./\-]((?:19|20)\d{2})\b"
)
# Resume role ranges often use month/year only: ``04/2026 – Present``.
_CONTENT_US_MONTH_YEAR_RE = re.compile(
    r"\b(\d{1,2})[./\-]((?:19|20)\d{2})\b"
)
_CONTENT_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_CONTENT_MONTH_DATE_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+(\d{1,2}),?\s+((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
def latest_date_in_text(text: str | None) -> str:
    """Latest concrete year/date stamp in file body (ISO ``YYYY-MM-DDTHH:MM:SS``).

    ``Present`` is ignored — open-ended role ranges are not a freshness signal.
    A resume that ends a job with a real end date is newer evidence than one that
    still says ``…–Present`` for the same role.
    """
    raw = text or ""
    if not raw.strip():
        return ""
    stamps: list[str] = []
    for m in _CONTENT_ISO_DATE_RE.finditer(raw):
        stamps.append(f"{m.group(1)}-{m.group(2)}-{m.group(3)}T00:00:00")
    for m in _CONTENT_US_DATE_RE.finditer(raw):
        mo, d, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if 1 <= mo <= 12 and 1 <= d <= 31:
            stamps.append(f"{y}-{mo:02d}-{d:02d}T00:00:00")
    for m in _CONTENT_US_MONTH_YEAR_RE.finditer(raw):
        mo, y = int(m.group(1)), m.group(2)
        if 1 <= mo <= 12:
            stamps.append(f"{y}-{mo:02d}-01T00:00:00")
    months = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
        "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
        "november": 11, "december": 12,
    }
    for m in _CONTENT_MONTH_DATE_RE.finditer(raw):
        mo = months[m.group(1).lower()]
        d, y = int(m.group(2)), m.group(3)
        if 1 <= d <= 31:
            stamps.append(f"{y}-{mo:02d}-{d:02d}T00:00:00")
    for m in _CONTENT_YEAR_RE.finditer(raw):
        y = m.group(1)
        if y != "1900":
            stamps.append(f"{y}-01-01T00:00:00")
    return max(stamps) if stamps else ""


def freshness_stamp(
    document_date: str | None,
    modified_time: str | None,
    content_text: str | None = None,
) -> str:
    """Single freshness stamp: max of mtime, document_date, and latest in-file date.

    Ask ranking uses this so a newly touched file or a file whose body carries a
    recent year/date outranks older copies — without scrubbing dirty sources.
    """
    stamps: list[str] = []
    for value in (document_date, modified_time):
        stamp = _sortable_timestamp(value)
        if stamp:
            stamps.append(stamp)
    body = latest_date_in_text(content_text)
    if body:
        stamps.append(body)
    return max(stamps) if stamps else ""


def record_recency_key(record: Any) -> tuple:
    """Recency tuple for a file record / hit-like object."""
    # Prefer fact-card / summary body dates over a stale embedded document_date.
    blob_parts = [
        getattr(record, "fact_card", None) or "",
        getattr(record, "summary", None) or "",
    ]
    extracted = getattr(record, "extracted_text", None) or ""
    if extracted:
        blob_parts.append(extracted[:8_000])
    return fact_recency_key(
        getattr(record, "document_date", None),
        getattr(record, "modified_time", None),
        "\n".join(blob_parts),
    )


def _subjects_key(subjects: list[str]) -> str:
    parts = sorted({(s or "").strip().lower() for s in subjects if (s or "").strip()})
    return ",".join(parts) if parts else "document"


def _subjects_are_specific(subjects: list[str]) -> bool:
    parts = {(s or "").strip().lower() for s in subjects if (s or "").strip()}
    return bool(parts - _GENERIC_SUBJECTS)


def _location_source_rank(it: DatedFact) -> tuple:
    """Higher is better when choosing among competing location claims."""
    resume = 1 if looks_like_resume_doc(it.filename, it.path) else 0
    vendor = 1 if (
        looks_like_vendor_doc(it.filename, it.path)
        or is_vendor_location_text(it.line.text)
    ) else 0
    return (resume, 0 if vendor else 1, it.recency)


def reconcile_dated_facts(items: list[DatedFact]) -> list[DatedFact]:
    """Keep older unique facts; drop older duplicates/contradictions.

    Rules (newest documents first, with location exception):
    - Exact same kind+text → keep first (newest source only).
    - Same specific subjects + singular kind with different text → contradiction;
      keep newer, drop older — except ``location``/``address``, where resume
      contact headers beat vendor invoice HQs even if the invoice is newer.
    - Generic subjects (e.g. ``document``) never contradict across files by kind
      alone — only exact text dedupe applies.
    - Non-conflicting older facts are retained.
    """
    if not items:
        return []

    def _order_key(it: DatedFact) -> tuple:
        kind = (it.line.kind or "").strip().lower() or "fact"
        if kind in {"location", "address"}:
            resume, non_vendor, rec = _location_source_rank(it)
            return (resume, non_vendor, rec, it.path, kind, (it.line.text or "").lower())
        return (0, 1, it.recency, it.path, kind, (it.line.text or "").lower())

    ordered = sorted(items, key=_order_key, reverse=True)
    kept: list[DatedFact] = []
    seen_exact: set[str] = set()
    singular_claim: dict[str, str] = {}  # subjects|kind -> text.lower() of winner

    for it in ordered:
        ln = it.line
        text_l = (ln.text or "").strip().lower()
        kind = (ln.kind or "fact").strip().lower() or "fact"
        # Never keep vendor HQ locations attributed to a person.
        if kind in {"location", "address"} and (
            looks_like_vendor_doc(it.filename, it.path) or is_vendor_location_text(ln.text)
        ):
            continue
        exact = f"{kind}|{text_l}"
        if exact in seen_exact:
            continue
        if _subjects_are_specific(ln.subjects) and kind in _SINGULAR_KINDS:
            claim = f"{_subjects_key(ln.subjects)}|{kind}"
            prior = singular_claim.get(claim)
            if prior is not None and prior != text_l:
                # Older (or equal) contradictory claim — skip.
                continue
            if prior is None:
                singular_claim[claim] = text_l
        seen_exact.add(exact)
        kept.append(it)

    # Pack newer sources first so the context budget prefers updated facts.
    kept.sort(
        key=lambda it: (
            it.recency,
            it.path,
            it.line.kind,
            (it.line.text or "").lower(),
        ),
        reverse=True,
    )
    return kept


def identity_stub_from_card(
    yaml_text: str,
    *,
    filename: str,
    path: str,
    modified_time: str | None,
    document_date: str | None,
    summary: str | None = None,
    max_chars: int = 900,
) -> str:
    """Compact per-doc stub without chunk dumps — for listing / no-line-match cases."""
    summary_bit = (summary or "").strip()
    if not summary_bit and yaml_text:
        for raw in yaml_text.splitlines():
            line = raw.strip()
            if line.lower().startswith("summary:"):
                summary_bit = line.split(":", 1)[-1].strip()
                break
    body = (
        f"### Source: {filename}\n"
        f"Path: {path}\n"
        f"Modified: {modified_time or 'unknown'}\n"
        f"Document revision/date (file metadata — not a life event): {document_date or 'unknown'}\n"
        f"Attributed lines: 0\n\n"
        f"```yaml\n"
        f"filename: {filename}\n"
        f"summary: {summary_bit or '(none)'}\n"
        f"```"
    )
    # Keep the full stub for diagnosis (no mid-field ellipsis truncation).
    _ = max_chars
    return body


def strip_fact_card_chunks(yaml_text: str, *, max_chars: int = 4000) -> str:
    """Drop [[section:chunk:*]] bodies so fallback context stays bounded."""
    if not yaml_text:
        return ""
    sections = split_yaml_sections(yaml_text)
    if not sections:
        return yaml_text[:max_chars]
    keep = [
        s
        for s in sections
        if not s.section_id.startswith("chunk") and s.section_id not in {"raw", "excerpt"}
    ]
    if not keep:
        keep = sections[:1]
    out = []
    total = 0
    for s in keep:
        block = f"[[section:{s.section_id}]]\n{s.body.strip()}\n"
        if total and total + len(block) > max_chars:
            break
        out.append(block)
        total += len(block)
    return "\n".join(out).strip()[:max_chars]



def select_sections_for_query(
    yaml_text: str,
    query: str,
    *,
    max_chars: int = 4000,
    min_sections: int = 1,
    always_ids: tuple[str, ...] = ("identity", "lines"),
    preferred_ids: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Legacy section picker; prefer select_attributed_lines for Ask."""
    sections = split_yaml_sections(yaml_text)
    if not sections:
        return "", []
    tokens = query_tokens(query)
    by_id = {s.section_id: s for s in sections}
    # Prefer lines section when present.
    chosen: list[YamlSection] = []
    seen: set[str] = set()

    def _add(sec: YamlSection | None) -> None:
        if not sec or sec.section_id in seen:
            return
        chosen.append(sec)
        seen.add(sec.section_id)

    for sid in preferred_ids or []:
        _add(by_id.get(sid))
    for sid in always_ids:
        _add(by_id.get(sid))
    if "lines" in by_id:
        _add(by_id["lines"])
    for sec in sections:
        if sec.section_id.startswith("chunk:"):
            continue
        blob = sec.body.lower()
        if tokens and sum(1 for t in tokens if t in blob) >= min(2, len(tokens)):
            _add(sec)
        if len(chosen) >= 6:
            break

    parts: list[str] = []
    used: list[str] = []
    total = 0
    for sec in chosen:
        block = f"[[section:{sec.section_id}]]\n{sec.body}".strip()
        if total and total + len(block) + 2 > max_chars:
            break
        parts.append(block)
        used.append(sec.section_id)
        total += len(block) + 2
    return "\n\n".join(parts).strip(), used


def chunk_text_for_yaml(text: str, *, chunk_chars: int = 1200, max_chunks: int = 40) -> list[str]:
    """Split document text into grounded YAML content chunks."""
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if not paras:
        paras = [cleaned]
    chunks: list[str] = []
    buf = ""
    for para in paras:
        if not buf:
            buf = para
        elif len(buf) + 2 + len(para) <= chunk_chars:
            buf = f"{buf}\n\n{para}"
        else:
            chunks.append(buf)
            buf = para
            if len(chunks) >= max_chunks:
                return chunks
    if buf and len(chunks) < max_chunks:
        chunks.append(buf)
    final: list[str] = []
    for ch in chunks:
        if len(ch) <= chunk_chars * 2:
            final.append(ch)
            continue
        for i in range(0, len(ch), chunk_chars):
            final.append(ch[i : i + chunk_chars])
            if len(final) >= max_chunks:
                return final
    return final[:max_chunks]


def split_text_segments(text: str, segment_chars: int, max_segments: int) -> list[str]:
    """Split long extracted text into indexing segments (paragraph-aware)."""
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return []
    segment_chars = max(4_000, int(segment_chars or 50_000))
    max_segments = max(1, int(max_segments or 1))
    if len(cleaned) <= segment_chars:
        return [cleaned]
    paras = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if not paras:
        paras = [cleaned]
    segments: list[str] = []
    buf = ""
    for para in paras:
        if not buf:
            candidate = para
        elif len(buf) + 2 + len(para) <= segment_chars:
            candidate = f"{buf}\n\n{para}"
        else:
            segments.append(buf)
            if len(segments) >= max_segments:
                return segments
            candidate = para
            if len(candidate) > segment_chars:
                # Hard-split oversized paragraphs.
                for i in range(0, len(candidate), segment_chars):
                    piece = candidate[i : i + segment_chars]
                    if len(segments) >= max_segments:
                        return segments
                    if i + segment_chars < len(candidate):
                        segments.append(piece)
                    else:
                        candidate = piece
                        break
        buf = candidate
    if buf and len(segments) < max_segments:
        if len(buf) <= segment_chars:
            segments.append(buf)
        else:
            for i in range(0, len(buf), segment_chars):
                if len(segments) >= max_segments:
                    break
                segments.append(buf[i : i + segment_chars])
    return segments[:max_segments]
