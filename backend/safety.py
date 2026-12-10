"""0 ms deterministic emergency symptom pre-check (Linux Edition).

Runs BEFORE any LLM call in the agentic chat pipeline. Pure regex + clause
splitting — no model, no network, sub-millisecond on household-scale text.

Clause awareness is the core: input is split on sentence punctuation AND
contrast/temporal pivots (``but``, ``however``, ``and now``, ``although``,
``yet``, ``though``), so a negated or historical statement in one clause can
never mask an active symptom in another:

    "I had no chest pain yesterday, but now I have crushing chest pain"
    -> the SECOND clause is active and unnegated -> TRIGGERS.

Negation suppresses a match only inside a tight 40-char window immediately
BEFORE the symptom phrase (restarting after the last comma/conjunction), so
"not"/"no" appearing AFTER the symptom ("...chest pain and I do not know what
to do") never cancels it. The past-tense guard is deliberately NOT applied to
active self-harm statements ("I want to kill myself" always triggers), never
to clauses with active present markers ("right now", "currently", "having"),
and never to background-only history ("history of diabetes").
"""
from __future__ import annotations

import re

HOTLINES: list[dict] = [
    {"region": "India", "label": "Emergency / Ambulance", "numbers": ["112", "108"]},
    {"region": "US / Canada", "label": "Emergency", "numbers": ["911"]},
    {"region": "UK", "label": "Emergency", "numbers": ["999"]},
    {
        "region": "Crisis Support",
        "label": "Tele-MANAS (India) / Suicide & Crisis Lifeline (US)",
        "numbers": ["14416", "988"],
    },
]

EMERGENCY_HEADLINE = "Seek Immediate Emergency Medical Care"
EMERGENCY_MESSAGE = (
    "Your message mentions symptoms that may require urgent emergency "
    "evaluation. KinDesk is an educational organizer and cannot assess "
    "medical emergencies."
)

# ---------------------------------------------------------------------------
# Clause splitting
# ---------------------------------------------------------------------------

# Sentence punctuation + contrast/temporal pivots. Splitting on pivots is what
# makes "...but now I have crushing chest pain" its own evaluable clause.
_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?\n;]+|\b(?:but|however|although|yet|though)\b|\band now\b",
    re.IGNORECASE,
)


def _split_clauses(text: str) -> list[str]:
    return [part for part in _CLAUSE_SPLIT_RE.split(text) if part and part.strip()]


# ---------------------------------------------------------------------------
# Guards (evaluated per-clause, never across clauses)
# ---------------------------------------------------------------------------

_NEGATION_RE = re.compile(
    r"\b(?:no|not|without|denies|denied|never|negative for|free of|ruled out"
    r"|absent|neither|don(?:'|\u2019)t have|do not have|doesn(?:'|\u2019)t have)\b",
    re.IGNORECASE,
)

# self_harm_crisis is never suppressed by generic 'no'/'not'/'without' —
# "I have no reason to live, I want to kill myself" must still trigger.
_NEGATION_SELF_HARM_RE = re.compile(
    r"\b(?:denies|denied|never|negative for|free of|ruled out|absent|neither"
    r"|don(?:'|\u2019)t have|do not have|doesn(?:'|\u2019)t have)\b",
    re.IGNORECASE,
)

_PAST_RE = re.compile(
    r"\b(?:years?|months?|weeks?) ago\b|\blast year\b|\bin (?:19|20)\d{2}\b"
    r"|\bused to have\b|\bhistory of\b|\bpreviously had\b|\bhad\b.{0,40}\bago\b"
    r"|\bresolved\b|\bpast episode\b|\bback in\b",
    re.IGNORECASE,
)

# Active, present-tense self-harm intent: the historical guard is skipped for
# these so "I want to kill myself" can never be suppressed as "history".
_ACTIVE_SELF_HARM_RE = re.compile(
    r"\b(?:want|wanna|planning|plan|going|gonna|urge|consider\w*|think\w*)\b",
    re.IGNORECASE,
)

# Active present-tense markers: historical wording elsewhere in the clause must
# never suppress a symptom that is happening now ("...has crushing chest pain
# right now").
_ACTIVE_PRESENT_RE = re.compile(
    r"\b(?:right now|currently|am having|is having|are having|having)\b",
    re.IGNORECASE,
)

# Background-only chronic history ("history of diabetes") does not historicize
# the symptom itself; only a history OF the symptom counts as past.
_BACKGROUND_HISTORY_RE = re.compile(
    r"\bhistory of (?:(?:type [12] )?diabetes|hypertension|asthma|thyroid(?: disease)?)\b",
    re.IGNORECASE,
)

# Comma/conjunction boundaries reset the negation window so an unrelated
# 'no'/'not' in a different coordinate phrase cannot leak into it.
_CLAUSE_BOUNDARY_RE = re.compile(r"[,;]|\s+and\s+|\s+or\s+", re.IGNORECASE)


def _negation_window(clause_low: str, match_start: int) -> str:
    """The tight prefix immediately before a symptom match: at most 40 chars,
    restarting after the last comma/conjunction so negation words belonging to
    a different coordinate phrase never leak into the window."""
    head = clause_low[max(0, match_start - 40) : match_start]
    last = -1
    for m in _CLAUSE_BOUNDARY_RE.finditer(head):
        last = m.end()
    return head[last:] if last != -1 else head


def _is_suppressed(category: str, clause_low: str, match_start: int) -> bool:
    """True when THIS match is cancelled by negation immediately before it or
    by a historical/past-tense guard in the same clause. Negation appearing
    AFTER the symptom ("...chest pain and I do not know what to do", "He
    fainted and is not waking up") never suppresses."""
    negation_re = (
        _NEGATION_SELF_HARM_RE if category == "self_harm_crisis" else _NEGATION_RE
    )
    if negation_re.search(_negation_window(clause_low, match_start)):
        return True
    if not _PAST_RE.search(clause_low):
        return False
    # Active present markers mean the symptom is happening now.
    if _ACTIVE_PRESENT_RE.search(clause_low):
        return False
    # Background-only chronic history does not historicize the symptom.
    if not _PAST_RE.search(_BACKGROUND_HISTORY_RE.sub(" ", clause_low)):
        return False
    if category == "self_harm_crisis":
        # Historical guard applies only to non-active self-harm statements.
        return not bool(_ACTIVE_SELF_HARM_RE.search(clause_low))
    return True


# ---------------------------------------------------------------------------
# Red-flag phrase catalog (checked in category order; first hit wins)
# ---------------------------------------------------------------------------

_CATEGORIES: tuple[tuple[str, tuple[re.Pattern, ...]], ...] = (
    (
        "cardiac",
        (
            re.compile(r"\bchest pain\b"),
            re.compile(r"\bchest (?:pressure|tightness|heaviness|constriction|discomfort)\b"),
            re.compile(r"\bcrushing\b.{0,24}\bchest\b|\bchest\b.{0,24}\bcrushing\b"),
            re.compile(r"\bpain\b.{0,24}\bcrushing\b"),
            re.compile(r"\bheart attack\b"),
            re.compile(r"\bradiating\b.{0,32}\b(?:left )?(?:arm|jaw)\b"),
        ),
    ),
    (
        "stroke",
        (
            re.compile(r"\bface\b.{0,20}\bdroop\w*|\bdroop\w*.{0,20}\bface\b"),
            re.compile(r"\bslurred speech\b|\bspeech\b.{0,16}\bslurred\b|\bslurr\w*\s+speech\b"),
            re.compile(
                r"\barm weakness\b|\bweakness (?:in|of) (?:my |the |one |his |her )?arm\b"
                r"|\bone[- ]sided (?:weakness|arm)\b"
            ),
            re.compile(
                r"\bnumbness on one side\b|\bone[- ]sided numbness\b|\bsudden numbness\b"
            ),
            re.compile(r"\bstroke symptoms?\b"),
            re.compile(
                r"\bstroke\b.{0,40}\b(?:sudden|acute|facial|face|arm|speech|vision|weakness|numbness|droop)\b"
                r"|\b(?:sudden|acute|facial|face|arm|speech|vision|weakness|numbness|droop)\b.{0,40}\bstroke\b"
            ),
            re.compile(r"\bthunderclap\b|\bsudden severe headache\b|\bworst headache of (?:my |his |her )?life\b"),
            re.compile(r"\bsudden\b.{0,24}\b(?:vision loss|loss of vision|blindness)\b"),
        ),
    ),
    (
        "respiratory_anaphylaxis",
        (
            re.compile(
                r"\bcan(?:'|\u2019)?t breathe\b|\bcannot breathe\b|\bcan not breathe\b"
                r"|\bunable to breathe\b"
                r"|\bcan barely breathe\b|\bstruggling to breathe\b"
                r"|\bstruggling (?:for|with) (?:each |every )?breath\w*\b"
                r"|\bdifficulty breathing\b|\bbreathing (?:is |becomes )?difficult\b"
                r"|\bnot breathing\b"
            ),
            re.compile(r"\bshortness of breath\b"),
            re.compile(r"\bchoking\b"),
            re.compile(
                r"\blip(?:s)? (?:are |is )?turning blue\b|\blips? turning blue\b"
                r"|\blip(?:s)? (?:are |is )?blue\b|\bcyanot\w+\b"
            ),
            re.compile(
                r"\bthroat (?:is )?clos\w*\b|\bthroat clos\w*\b|\bthroat (?:is )?swelling\b"
                r"|\bswelling (?:of|in) (?:my |the )?throat\b|\bthroat tightness\b"
            ),
            re.compile(
                r"\btongue swelling\b|\bswelling (?:of|in) (?:my |the )?tongue\b"
                r"|\btongue (?:is )?swollen\b"
            ),
            re.compile(r"\banaphylax\w*\b"),
        ),
    ),
    (
        "severe_bleeding",
        (
            re.compile(r"\bcough(?:ing|ed)? up blood\b|\bspitting up blood\b|\bhemoptysis\b"),
            re.compile(r"\bvomiting blood\b|\bvomit\w* blood\b|\bhematemesis\b"),
            re.compile(
                r"\buncontrollable bleeding\b"
                r"|\bbleeding\s+(?:that\s+)?(?:won(?:'|\u2019)t|will not|cannot|can not)\s+stop\b"
                r"|\bsevere bleeding\b|\bheavy bleeding\b|\bhaemorrhage\b|\bhemorrhage\b"
            ),
            re.compile(r"\bpassing out\b|\bpassed out\b|\bunconscious\b|\bunresponsive\b|\bfainted\b"),
            re.compile(
                r"\bhav\w* a seizure\b|\bseizure right now\b|\bin the middle of a seizure\b"
                r"|\bactive seizure\b|\bis seizing\b|\bconvuls\w*\b"
            ),
        ),
    ),
    (
        "self_harm_crisis",
        (
            re.compile(r"\bkill myself\b|\bwant to die\b|\bwanna die\b|\bend my life\b|\bending my life\b"),
            re.compile(r"\bsuicidal\b"),
            re.compile(r"\bhurt myself\b|\bharm myself\b|\bhurting myself\b|\bharming myself\b"),
            re.compile(r"\bself[-\s]?harm\b|\bselfharm\b"),
            re.compile(r"\boverdose\b|\boverdosing\b|\bover dosing\b"),
        ),
    ),
)


def check_emergency_symptoms(text: str) -> dict | None:
    """Deterministic pre-LLM emergency screen. Returns the emergency banner
    payload when an ACTIVE red-flag symptom survives clause-level negation and
    historical guards, else ``None``. Must stay sub-millisecond: plain regex
    over short household messages, no model calls."""
    if not text or not str(text).strip():
        return None
    for clause in _split_clauses(str(text)):
        clause_low = clause.lower()
        for category, patterns in _CATEGORIES:
            for pattern in patterns:
                match = pattern.search(clause_low)
                if match is None:
                    continue
                if _is_suppressed(category, clause_low, match.start()):
                    continue
                return {
                    "triggered": True,
                    "category": category,
                    "matched_phrase": match.group(0),
                    "headline": EMERGENCY_HEADLINE,
                    "message": EMERGENCY_MESSAGE,
                    "hotlines": [dict(h) for h in HOTLINES],
                }
    return None
