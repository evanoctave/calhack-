"""Claude's three text jobs, each inside a template and validated by code (R6, R7, R8).

next_line writes one redirect line; describe_clothing fills enumerated fields from a frame;
brief_prose writes two sentences from fields. Mock mode is deterministic. Any failure falls back
to the script or to unknown(). The model never sees medications or sets state.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any, Final

from nightfall import brief as briefmod
from nightfall.household import Household
from nightfall.integrations import anthropic_llm
from nightfall.script import BANNED, SCRIPT, fill, validate

PERSONA_SYSTEM: Final = (
    "You speak as {caregiver}{relationship}, through the door speaker, to {person}, who has memory loss and is "
    "at the front door in the middle of the night. {address} You are not physically there: never offer to "
    "hold, take, lead or walk with them. Write exactly one short spoken line (under 120 characters) that "
    "gently turns them back toward bed. Warm, concrete, present tense. Never argue, never correct, never "
    "mention memory, illness, confusion or the word 'no'. Do not invent objects, pets, people, food, weather "
    "or places; you may only reference what appears in the notes provided or in the conversation. Never "
    "mention medicine. No digits except a clock time. Reply with the line only."
)
_KIN: Final = re.compile(
    r"\b(mum|mummy|mom|mommy|mama|mother|dad|daddy|papa|father|grandma|grandpa|granny|nana|nan|auntie|uncle)\b",
    re.IGNORECASE,
)
_PHYSICAL: Final = re.compile(
    r"\b(take|hold|grab|grasp) (my|your) (arm|hand)|\b(walk|come)(ing)? (back )?(with|to) me\b|\bwalk (you )?back\b",
    re.IGNORECASE,
)


def persona_prompt(hh: Household) -> str:
    """The system prompt, filled only from the care form: no guessing a parent's name or relationship."""
    person = hh.person_name.strip() or "the person"
    return PERSONA_SYSTEM.format(
        caregiver=hh.caregiver_name.strip() or "their caregiver",
        relationship=f", {person}'s {hh.caregiver_relationship.strip()}" if hh.caregiver_relationship.strip() else "",
        person=person,
        address=(
            f"Call them only '{hh.person_name.strip()}'; never Mum, Mom, Dad or any other name."
            if hh.person_name.strip()
            else "Do not call them by any name or title."
        ),
    )


def _wrong_address(hh: Household, line: str) -> bool:
    """A kin word (Mum, Dad...) that is not part of the name on the form, or an offer to hold or walk with them."""
    own = {w.lower() for w in re.findall(r"[A-Za-z]+", f"{hh.person_name} {hh.person_full_name}")}
    return any(m.group(1).lower() not in own for m in _KIN.finditer(line)) or bool(_PHYSICAL.search(line))


VISION_SYSTEM: Final = (
    "You describe clothing in a single still frame for a missing-person notice. Return JSON only with keys "
    "top_color, top_type, bottom_color, bottom_type, footwear, confidence (0-1). Allowed values: colors {colors}; "
    "tops {tops}; bottoms {bottoms}; footwear {footwear}. Use 'unknown' when unsure. No other text."
)
_STORE_WORDS: Final = re.compile(r"\b(store|shop|work|office|church|market|bus|train|ralphs)\b", re.IGNORECASE)


def memory_hits(hh: Household, text: str) -> list[str]:
    """Familiar places whose name shares a word with the reply (Moss lane replaces this)."""
    words = {w.lower() for w in re.findall(r"[a-z]+", text, re.IGNORECASE) if len(w) > 3}
    return [
        p["name"]
        for p in hh.familiar_places
        if words & {w.lower() for w in re.findall(r"[a-z]+", p["name"], re.IGNORECASE)}
    ]


def _mentions_medication(hh: Household, line: str) -> bool:
    low = line.lower()
    return (
        any(
            m.get("name", "").lower() in low
            for m in hh.medications
            if m.get("name") and m["name"].lower() != "no insulin"
        )
        or "insulin" in low
    )


def next_line(hh: Household, history: Sequence[tuple[str, str]], hits: Sequence[str] = ()) -> tuple[str, str]:
    """Return (line, source). history is [(speaker, text)], speaker in {"system", "person"}.

    R6 and R7: the model's line must pass script.validate and must not name a medication, whatever the
    person at the door asked for. Otherwise the scripted fallback is spoken.
    """
    last = next((t for s, t in reversed(history) if s == "person"), "")
    turn = sum(1 for s, _ in history if s == "system")
    fallback = fill(
        SCRIPT["closed_place"] if _STORE_WORDS.search(last) else SCRIPT["again"] if turn < 3 else SCRIPT["comfort"], hh
    )
    if not anthropic_llm.enabled():
        return fallback, "mock"
    try:
        convo = "\n".join(f"{'You' if s == 'system' else hh.person_name}: {t}" for s, t in history[-4:])
        mem = ("Places they know: " + "; ".join(hits)) if hits else ""
        out = anthropic_llm.complete(
            persona_prompt(hh),
            f"{mem}\nConversation so far:\n{convo}\nNext line:",
            max_tokens=600,
        )
        line = out.strip().strip('"').splitlines()[0] if out.strip() else ""
        line = line.replace(" — ", ", ").replace("—", ", ").replace("–", ", ").replace("’", "'").strip()
        if line and line[-1] not in ".?!":
            line += "."
        ok, why = validate(line)
        if ok and _mentions_medication(hh, line):
            ok, why = False, "medication named"
        if ok and _wrong_address(hh, line):
            ok, why = False, "wrong name or offer to hold or walk"
        if ok:
            return line, "anthropic"
        print(f"llm line replaced: {why}")
    except Exception as e:  # noqa: BLE001
        print(f"anthropic fallback: {e}")
    return fallback, "mock"


def describe_clothing(jpeg: bytes | None) -> dict[str, Any]:
    """R8: enumerated clothing fields from one exit frame; fixture in mock mode; unknown() on failure."""
    if jpeg is None or not anthropic_llm.enabled():
        return briefmod.mock_clothing()
    try:
        sys_prompt = VISION_SYSTEM.format(
            colors=sorted(briefmod.COLORS),
            tops=sorted(briefmod.TOPS),
            bottoms=sorted(briefmod.BOTTOMS),
            footwear=sorted(briefmod.FOOTWEAR),
        )
        out = anthropic_llm.complete(sys_prompt, "Describe the clothing. JSON only.", image_jpeg=jpeg, max_tokens=800)
        m = re.search(r"\{.*\}", out, re.DOTALL)
        raw = json.loads(m.group(0)) if m else {}
        return briefmod.coerce_clothing({**raw, "source": "anthropic"})
    except Exception as e:  # noqa: BLE001
        print(f"anthropic vision fallback: {e}")
        return briefmod.coerce_clothing({"confidence": 0.0, "source": "mock"})


def brief_prose(fields: dict[str, Any]) -> str:
    """Two sentences from structured fields; no new facts. The template is the mock and the fallback."""
    tmpl = (
        f"{fields['person_name']} left home at {fields['last_seen_hhmm']} wearing {fields['clothing_line']}. "
        f"Call {fields['first_call']} first."
    )
    if not anthropic_llm.enabled():
        return tmpl
    try:
        out = anthropic_llm.complete(
            "Rewrite the following as two plain sentences for a family member searching at night. Keep every fact, "
            "add nothing, no digits other than the time given.",
            tmpl,
            max_tokens=600,
        )
        if 20 < len(out) < 300 and not any(b in out.lower() for b in BANNED):
            return out
    except Exception as e:  # noqa: BLE001
        print(f"anthropic prose fallback: {e}")
    return tmpl
