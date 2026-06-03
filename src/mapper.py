"""Map detected form fields to profile values using Claude.

Output contract
---------------
Each FormField becomes exactly one FillInstruction with:

  status="confident"  value=<answer>   source=<profile_key>        confidence ≥ 0.8
  status="inferred"   value=<answer>   source="inferred from resume" confidence 0.3–0.79
  status="unknown"    value=""         source="unknown"             confidence 0.0

Claude NEVER invents an answer. Unknown fields are left blank for the human.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from src.browser import FillInstruction, FormField
from src.profile import Profile, load_resume_text

load_dotenv(Path(__file__).parent.parent / ".env")

MODEL = os.getenv("MAPPER_MODEL", "claude-sonnet-4-6")

# ---------------------------------------------------------------------------
# Tool schema — guarantees a mapping entry for every detected field
# ---------------------------------------------------------------------------

_MAPPING_TOOL: dict = {
    "name": "map_form_fields",
    "description": (
        "Return one mapping object per form field. "
        "Every field in the input must appear exactly once in the output."
    ),
    "input_schema": {
        "type": "object",
        "required": ["mappings"],
        "properties": {
            "mappings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": [
                        "field_name", "value", "source",
                        "confidence", "status", "reasoning",
                    ],
                    "properties": {
                        "field_name": {
                            "type": "string",
                            "description": "Matches the 'name' field from the form field descriptor.",
                        },
                        "value": {
                            "type": "string",
                            "description": (
                                "The answer to fill in. Empty string when status is 'unknown'."
                            ),
                        },
                        "source": {
                            "type": "string",
                            "description": (
                                "The profile key used (e.g. 'email', 'why_this_role'), "
                                "or 'inferred from resume', or 'unknown'."
                            ),
                        },
                        "confidence": {
                            "type": "number",
                            "minimum": 0.0,
                            "maximum": 1.0,
                            "description": (
                                "0.8–1.0 for confident profile match, "
                                "0.3–0.79 for inferred from resume, "
                                "0.0 for unknown."
                            ),
                        },
                        "status": {
                            "type": "string",
                            "enum": ["confident", "inferred", "unknown"],
                        },
                        "reasoning": {
                            "type": "string",
                            "description": "One sentence explaining how you arrived at this value.",
                        },
                    },
                },
            }
        },
    },
}

# ---------------------------------------------------------------------------
# System prompt — the rules Claude follows when mapping
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are filling out a job application form on behalf of a candidate.
Your only job is to map each detected form field to a value from the candidate's profile or resume.

STRICT RULES — violating any of these is not acceptable:

1. NEVER invent, guess, or fabricate any fact. If you don't have a reliable source, use status="unknown" and value="".
2. For each field use exactly one of three statuses:
   - "confident"  → the profile JSON contains a direct, reliable answer. confidence ≥ 0.8.
   - "inferred"   → the resume text has enough context to compose a reasonable answer,
                    but the field isn't directly in the profile. confidence 0.3–0.79.
                    Write only what the resume actually says. Do not embellish.
   - "unknown"    → you have no reliable basis at all. Set value="" and confidence=0.
3. For motivational / open-ended questions ("Why this role?", "Tell us about yourself",
   "Cover letter"), prefer profile.standard_answers fields (why_this_role, cover_letter,
   career_summary) over improvising from the resume.
4. For checkboxes and selects, match the exact option text where possible.
5. For salary fields use current_ctc or expected_ctc from the profile, never a made-up number.
6. Return one mapping per field. Do not skip any field.
"""

# ---------------------------------------------------------------------------
# Build the user message
# ---------------------------------------------------------------------------

def _build_user_message(fields: list[FormField], profile: Profile, resume_text: str) -> str:
    flat = profile.as_flat_dict()

    field_descriptors = [
        {
            "name": f.name or f.label,
            "label": f.label,
            "field_type": f.field_type,
            "options": f.options,
            "required": f.required,
            "placeholder": f.placeholder,
        }
        for f in fields
    ]

    parts = [
        "## PROFILE DATA (structured key→value)\n```json",
        json.dumps(flat, indent=2),
        "```",
        "",
        "## RESUME TEXT (full verbatim content for free-text questions)",
        resume_text if resume_text else "(resume.txt not found — run python -m src.import_resume first)",
        "",
        "## FORM FIELDS TO MAP",
        "```json",
        json.dumps(field_descriptors, indent=2),
        "```",
        "",
        "Map every field above. Return results via the map_form_fields tool.",
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def map_fields(
    fields: list[FormField],
    profile: Profile,
    resume_text: str | None = None,
) -> list[FillInstruction]:
    """Call Claude to map each FormField to a FillInstruction.

    Parameters
    ----------
    fields:       Fields detected by browser.scan_fields().
    profile:      Loaded and validated Profile.
    resume_text:  Plain text from resume.txt. Pass None to auto-load.
    """
    if resume_text is None:
        resume_text = load_resume_text()

    if not fields:
        return []

    client = anthropic.Anthropic()
    user_msg = _build_user_message(fields, profile, resume_text)

    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        system=_SYSTEM_PROMPT,
        tools=[_MAPPING_TOOL],
        tool_choice={"type": "tool", "name": "map_form_fields"},
        messages=[{"role": "user", "content": user_msg}],
    )

    tool_block = next(b for b in response.content if b.type == "tool_use")
    raw_mappings: list[dict] = tool_block.input["mappings"]  # type: ignore[index]

    # Index raw mappings by field_name for O(1) lookup
    by_name: dict[str, dict] = {m["field_name"]: m for m in raw_mappings}

    instructions: list[FillInstruction] = []
    for f in fields:
        key = f.name or f.label
        m = by_name.get(key)
        if m is None:
            # Claude missed this field — treat as unknown
            instructions.append(
                FillInstruction(
                    field=f,
                    value="",
                    source="unknown",
                    confidence=0.0,
                    status="unknown",
                    reasoning="Not returned by mapper — please fill manually.",
                )
            )
        else:
            status = m.get("status", "unknown")
            confidence = float(m.get("confidence", 0.0))
            # Enforce the rule: unknown → empty value
            value = m.get("value", "") if status != "unknown" else ""
            instructions.append(
                FillInstruction(
                    field=f,
                    value=value,
                    source=m.get("source", "unknown"),
                    confidence=confidence,
                    status=status,
                    reasoning=m.get("reasoning", ""),
                )
            )

    return _sort_for_review(instructions)


def _sort_for_review(instructions: list[FillInstruction]) -> list[FillInstruction]:
    """Sort so unknowns and low-confidence inferences appear first in the review UI.

    Order: unknown → inferred → confident (within each group: by confidence asc).
    """
    rank = {"unknown": 0, "inferred": 1, "confident": 2}
    return sorted(instructions, key=lambda i: (rank[i.status], i.confidence))
