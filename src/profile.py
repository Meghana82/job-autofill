"""Load and validate the user's profile from profile.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------

class Location(BaseModel):
    city: str
    state: str
    country: str
    zip: str = ""


class Personal(BaseModel):
    full_name: str
    first_name: str
    last_name: str
    email: str
    phone: str
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""
    location: Location


class Experience(BaseModel):
    title: str
    company: str
    start_date: str
    end_date: str
    description: str = ""


class Education(BaseModel):
    degree: str
    institution: str
    graduation_year: str
    gpa: str = ""


class StandardAnswers(BaseModel):
    # Core — required
    why_this_role: str
    notice_period_days: int
    current_ctc_inr_lpa: float
    expected_ctc_inr_lpa: float
    earliest_start_date: str
    work_authorization: str

    # Common optional
    willing_to_relocate: bool = True
    preferred_work_mode: str = "Hybrid"
    cover_letter: str = ""
    salary_expectations: str = ""
    references_available: bool = True

    # VC / IB / Strategy-specific optional fields
    sector_focus: str = ""
    deal_types_experience: str = ""
    investment_thesis_example: str = ""
    why_switching_from_consulting: str = ""
    board_presentation_experience: str = ""
    languages: str = ""
    cfa_or_certifications: str = ""
    gmat_score: str = ""
    availability_for_case_interview: str = ""

    # Catch-all so future custom keys in profile.json don't break validation
    model_config = {"extra": "allow"}


# ---------------------------------------------------------------------------
# Root model
# ---------------------------------------------------------------------------

class Profile(BaseModel):
    personal: Personal
    resume_path: str = ""
    experience: list[Experience] = []
    education: list[Education] = []
    skills: list[str] = []
    total_years_experience: int = 0
    standard_answers: StandardAnswers

    def resolved_resume_path(self, base_dir: Path) -> Path | None:
        """Return an absolute path to resume.pdf if it exists, else None."""
        if not self.resume_path:
            return None
        p = Path(self.resume_path)
        if not p.is_absolute():
            p = base_dir / p
        return p if p.exists() else None

    def as_flat_dict(self) -> dict[str, Any]:
        """Return a flat key→value dict the Claude mapper uses as a lookup table.

        All experience entries are included so the mapper can pick the most
        relevant one for a given field (e.g. IB internship for 'banking background').
        """
        d: dict[str, Any] = {}

        # personal
        p = self.personal
        d.update({
            "full_name": p.full_name,
            "first_name": p.first_name,
            "last_name": p.last_name,
            "email": p.email,
            "phone": p.phone,
            "linkedin_url": p.linkedin,
            "github_url": p.github,
            "portfolio_url": p.portfolio,
            "city": p.location.city,
            "state": p.location.state,
            "country": p.location.country,
            "zip": p.location.zip,
        })

        # all experience entries (current + history)
        if self.experience:
            latest = self.experience[0]
            d.update({
                "current_title": latest.title,
                "current_company": latest.company,
                "current_role_description": latest.description,
            })
            # Provide a condensed career summary for open-ended "background" fields
            summary_parts = []
            for exp in self.experience:
                summary_parts.append(f"{exp.title} at {exp.company} ({exp.start_date}–{exp.end_date}): {exp.description}")
            d["career_summary"] = " | ".join(summary_parts)

        # education — primary degree + secondary if present
        if self.education:
            edu = self.education[0]
            d.update({
                "degree": edu.degree,
                "university": edu.institution,
                "graduation_year": edu.graduation_year,
                "gpa": edu.gpa,
            })
        if len(self.education) > 1:
            edu2 = self.education[1]
            d.update({
                "undergraduate_degree": edu2.degree,
                "undergraduate_university": edu2.institution,
                "undergraduate_graduation_year": edu2.graduation_year,
            })

        # skills
        d["skills"] = ", ".join(self.skills)
        d["total_years_experience"] = str(self.total_years_experience)

        # standard answers — core
        sa = self.standard_answers
        d.update({
            "why_this_role": sa.why_this_role,
            "notice_period_days": str(sa.notice_period_days),
            "current_ctc": str(sa.current_ctc_inr_lpa),
            "expected_ctc": str(sa.expected_ctc_inr_lpa),
            "earliest_start_date": sa.earliest_start_date,
            "work_authorization": sa.work_authorization,
            "willing_to_relocate": "Yes" if sa.willing_to_relocate else "No",
            "preferred_work_mode": sa.preferred_work_mode,
            "cover_letter": sa.cover_letter,
            "salary_expectations": sa.salary_expectations,
        })

        # standard answers — VC/IB/Strategy extras (only if set)
        optional_fields = [
            "sector_focus", "deal_types_experience", "investment_thesis_example",
            "why_switching_from_consulting", "board_presentation_experience",
            "languages", "cfa_or_certifications", "gmat_score",
            "availability_for_case_interview",
        ]
        for key in optional_fields:
            val = getattr(sa, key, "") or ""
            if val:
                d[key] = val

        # any extra keys added via model_config extra="allow"
        for key, val in sa.__pydantic_extra__.items():
            if val not in (None, ""):
                d[key] = str(val)

        return d


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

_PROFILE_PATH = Path(__file__).parent.parent / "profile.json"
_RESUME_TEXT_PATH = Path(__file__).parent.parent / "resume.txt"


def load_profile(path: Path | str | None = None) -> Profile:
    """Load profile.json and return a validated Profile.

    Raises FileNotFoundError if the file is missing, or ValidationError if the
    data doesn't match the schema.
    """
    p = Path(path) if path else _PROFILE_PATH
    if not p.exists():
        raise FileNotFoundError(
            f"Profile not found at {p}. "
            "Copy profile.example.json to profile.json and fill in your details."
        )
    with p.open() as f:
        data = json.load(f)
    return Profile.model_validate(data)


def load_resume_text(path: Path | str | None = None) -> str:
    """Return the plain-text resume extracted by import_resume.py, or '' if not yet generated."""
    p = Path(path) if path else _RESUME_TEXT_PATH
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8").strip()


def save_answer_to_profile(key: str, value: str, profile_path: Path | str | None = None) -> None:
    """Write a new key/value pair into standard_answers in profile.json.

    Used by the review app's learning loop: when the user fills in an unknown
    field and checks 'save to profile', this persists the answer so future
    applications already know it.
    """
    p = Path(profile_path) if profile_path else _PROFILE_PATH
    if not p.exists():
        raise FileNotFoundError(f"profile.json not found at {p}")

    with p.open() as f:
        data = json.load(f)

    data.setdefault("standard_answers", {})[key] = value

    with p.open("w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
