"""One-time setup: parse resume.pdf → profile.json + resume.txt using Claude.

Usage:
    python -m src.import_resume                  # reads resume.pdf in project root
    python -m src.import_resume path/to/cv.pdf   # explicit path

What it does:
  1. Sends the PDF directly to Claude (no local PDF library needed).
  2. Claude extracts personal info, all experience, education, skills, and a
     plain-text transcription of the resume.
  3. Saves resume.txt (used by the mapper for free-text question context).
  4. Merges the structured data into profile.json — if profile.json already
     exists, standard_answers are preserved (they're hand-crafted); everything
     else is updated from the resume.
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import anthropic
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(PROJECT_ROOT / ".env")

PROFILE_PATH = PROJECT_ROOT / "profile.json"
RESUME_TEXT_PATH = PROJECT_ROOT / "resume.txt"

MODEL = "claude-opus-4-7"   # best quality for the one-time parse

# ---------------------------------------------------------------------------
# Tool schema — forces Claude to return structured output
# ---------------------------------------------------------------------------

_PARSE_TOOL: dict = {
    "name": "save_resume_data",
    "description": (
        "Save all information extracted from the resume PDF into a structured format."
    ),
    "input_schema": {
        "type": "object",
        "required": [
            "resume_plain_text", "personal", "experience",
            "education", "skills", "total_years_experience",
        ],
        "properties": {
            "resume_plain_text": {
                "type": "string",
                "description": (
                    "Full verbatim plain-text transcription of the resume. "
                    "Preserve all content including bullet points and dates."
                ),
            },
            "personal": {
                "type": "object",
                "required": ["full_name", "first_name", "last_name", "email", "phone"],
                "properties": {
                    "full_name":  {"type": "string"},
                    "first_name": {"type": "string"},
                    "last_name":  {"type": "string"},
                    "email":      {"type": "string"},
                    "phone":      {"type": "string"},
                    "linkedin":   {"type": "string", "default": ""},
                    "github":     {"type": "string", "default": ""},
                    "portfolio":  {"type": "string", "default": ""},
                    "location": {
                        "type": "object",
                        "properties": {
                            "city":    {"type": "string"},
                            "state":   {"type": "string"},
                            "country": {"type": "string"},
                            "zip":     {"type": "string", "default": ""},
                        },
                    },
                },
            },
            "experience": {
                "type": "array",
                "description": "All roles, most-recent first.",
                "items": {
                    "type": "object",
                    "required": ["title", "company", "start_date", "end_date"],
                    "properties": {
                        "title":       {"type": "string"},
                        "company":     {"type": "string"},
                        "start_date":  {"type": "string", "description": "YYYY-MM or 'present'"},
                        "end_date":    {"type": "string"},
                        "description": {"type": "string", "default": ""},
                    },
                },
            },
            "education": {
                "type": "array",
                "description": "All degrees, most-recent first.",
                "items": {
                    "type": "object",
                    "required": ["degree", "institution", "graduation_year"],
                    "properties": {
                        "degree":          {"type": "string"},
                        "institution":     {"type": "string"},
                        "graduation_year": {"type": "string"},
                        "gpa":             {"type": "string", "default": ""},
                    },
                },
            },
            "skills": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Distinct skills, tools, and competencies listed anywhere in the resume.",
            },
            "total_years_experience": {
                "type": "integer",
                "description": "Approximate total years of professional experience.",
            },
        },
    },
}

_PARSE_PROMPT = """\
Parse every piece of information from this resume PDF.

Rules:
- Extract ALL work experience entries in reverse-chronological order.
- Include ALL education entries.
- List EVERY skill, tool, certification, or competency mentioned anywhere.
- For resume_plain_text: provide the full verbatim text of the resume,
  preserving structure (bullet points, section headings, dates).
- Only extract what is explicitly stated. Do not infer or guess anything.
- Use the save_resume_data tool to return the result.
"""


# ---------------------------------------------------------------------------
# Core logic
# ---------------------------------------------------------------------------

def _pdf_to_b64(path: Path) -> str:
    return base64.standard_b64encode(path.read_bytes()).decode()


def _call_claude(pdf_b64: str) -> dict:
    client = anthropic.Anthropic()
    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        tools=[_PARSE_TOOL],
        tool_choice={"type": "tool", "name": "save_resume_data"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                    },
                    {"type": "text", "text": _PARSE_PROMPT},
                ],
            }
        ],
    )
    tool_block = next(b for b in response.content if b.type == "tool_use")
    return tool_block.input  # type: ignore[return-value]


def _merge_into_profile(parsed: dict) -> dict:
    """Merge parsed resume data into existing profile.json (if any).

    Preserves hand-crafted standard_answers; overwrites everything else.
    """
    existing_standard_answers: dict = {}
    existing_resume_path = "resume.pdf"

    if PROFILE_PATH.exists():
        with PROFILE_PATH.open() as f:
            existing = json.load(f)
        existing_standard_answers = existing.get("standard_answers", {})
        existing_resume_path = existing.get("resume_path", "resume.pdf")
        print("[import] Existing profile.json found — preserving standard_answers.")

    # Ensure location sub-dict has all required keys
    location = parsed.get("personal", {}).get("location") or {}
    location.setdefault("city", "")
    location.setdefault("state", "")
    location.setdefault("country", "")
    location.setdefault("zip", "")
    if parsed.get("personal"):
        parsed["personal"]["location"] = location

    profile: dict = {
        "personal": parsed.get("personal", {}),
        "resume_path": existing_resume_path,
        "experience": parsed.get("experience", []),
        "education": parsed.get("education", []),
        "skills": parsed.get("skills", []),
        "total_years_experience": parsed.get("total_years_experience", 0),
        "standard_answers": existing_standard_answers or _default_standard_answers(),
    }
    return profile


def _default_standard_answers() -> dict:
    """Minimal standard_answers shell so profile.json is valid on first import."""
    return {
        "why_this_role": "TODO: fill in your motivation for this role.",
        "notice_period_days": 30,
        "current_ctc_inr_lpa": 0,
        "expected_ctc_inr_lpa": 0,
        "earliest_start_date": "",
        "work_authorization": "",
        "willing_to_relocate": True,
        "preferred_work_mode": "Hybrid",
        "cover_letter": "",
        "salary_expectations": "",
    }


def import_resume(pdf_path: Path) -> None:
    if not pdf_path.exists():
        print(f"ERROR: resume PDF not found at {pdf_path}")
        sys.exit(1)

    print(f"Reading {pdf_path.name} ({pdf_path.stat().st_size // 1024} KB)…")
    pdf_b64 = _pdf_to_b64(pdf_path)

    print(f"Sending to Claude ({MODEL}) for parsing…")
    parsed = _call_claude(pdf_b64)

    # Save plain-text resume
    resume_text: str = parsed.pop("resume_plain_text", "")
    RESUME_TEXT_PATH.write_text(resume_text, encoding="utf-8")
    print(f"Saved resume text → {RESUME_TEXT_PATH.name}  ({len(resume_text)} chars)")

    # Build and save profile.json
    profile = _merge_into_profile(parsed)
    with PROFILE_PATH.open("w") as f:
        json.dump(profile, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(f"Saved profile     → {PROFILE_PATH.name}")
    print()
    print("Summary:")
    print(f"  Name       : {profile['personal'].get('full_name', '—')}")
    print(f"  Experience : {len(profile['experience'])} roles")
    print(f"  Education  : {len(profile['education'])} degrees")
    print(f"  Skills     : {len(profile['skills'])} items")
    print()
    if not profile["standard_answers"].get("why_this_role", "").startswith("TODO"):
        print("standard_answers carried over from previous profile.json.")
    else:
        print("ACTION REQUIRED: open profile.json and fill in standard_answers")
        print("  (why_this_role, notice_period_days, current_ctc_inr_lpa, etc.)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    default_pdf = PROJECT_ROOT / "resume.pdf"
    pdf_path = Path(sys.argv[1]) if len(sys.argv) > 1 else default_pdf
    import_resume(pdf_path)


if __name__ == "__main__":
    main()
