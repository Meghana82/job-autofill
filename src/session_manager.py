"""Per-request session state for the web app.

Each call to /start creates an AppSession and launches a daemon thread that
runs the full scan → map → (wait) → fill → submit pipeline asynchronously.
Flask routes read/write session state; the background thread signals
decision_event when ready for review, then waits for the user's choice.
"""

from __future__ import annotations

import asyncio
import base64
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Session dataclass
# ---------------------------------------------------------------------------

@dataclass
class AppSession:
    session_id: str
    url: str
    profile_json: dict          # raw dict from uploaded profile.json
    resume_bytes: bytes         # raw PDF bytes, b"" if not provided

    # Populated by the background thread as it progresses
    status: str = "starting"   # starting|scanning|mapping|reviewing|filling|done|rejected|error
    status_detail: str = ""    # human-readable sub-status for the polling page
    error_msg: str = ""

    resume_text: str = ""
    fields: list[dict] = field(default_factory=list)         # FormField dicts
    instructions: list[dict] = field(default_factory=list)   # FillInstruction dicts
    screenshot_b64: str = ""        # empty-form screenshot shown in review
    filled_screenshot_b64: str = "" # post-fill screenshot shown on done page

    # Cross-thread signalling
    decision_event: threading.Event = field(default_factory=threading.Event)
    decision: dict = field(default_factory=dict)  # {action, instructions, saves}
    updated_profile_json: dict = field(default_factory=dict)  # after learning-loop saves


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_sessions: dict[str, AppSession] = {}
_lock = threading.Lock()


def create_session(url: str, profile_json: dict, resume_bytes: bytes) -> AppSession:
    sid = str(uuid.uuid4())[:8]
    s = AppSession(session_id=sid, url=url, profile_json=profile_json,
                   resume_bytes=resume_bytes)
    with _lock:
        _sessions[sid] = s
    return s


def get_session(sid: str) -> AppSession | None:
    with _lock:
        return _sessions.get(sid)


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

def launch_session_thread(session: AppSession) -> threading.Thread:
    t = threading.Thread(target=_thread_entry, args=(session,), daemon=True)
    t.start()
    return t


def _thread_entry(session: AppSession) -> None:
    """Entry point for the daemon thread — runs its own asyncio event loop."""
    try:
        asyncio.run(_session_task(session))
    except Exception as exc:
        session.status = "error"
        session.error_msg = str(exc)
        import traceback
        traceback.print_exc()


async def _session_task(session: AppSession) -> None:
    from src.browser import (
        dict_to_instruction, fill_fields, instruction_to_dict,
        launch_browser, open_and_scan, submit_form, take_screenshot,
    )
    from src.mapper import map_fields as claude_map_fields
    from src.profile import Profile

    # ---- 1. Parse resume text (if PDF provided) ----------------------------
    if session.resume_bytes:
        session.status = "starting"
        session.status_detail = "Parsing resume with Claude…"
        try:
            session.resume_text = await _extract_resume_text(session.resume_bytes)
        except Exception as e:
            # Non-fatal — continue without resume text
            print(f"[session {session.session_id}] Resume parse failed: {e}")
            session.resume_text = ""

    # ---- 2. Validate profile -----------------------------------------------
    try:
        profile = Profile.model_validate(session.profile_json)
    except Exception as e:
        session.status = "error"
        session.error_msg = f"Invalid profile.json: {e}"
        return

    # ---- 3. Open browser and scan form -------------------------------------
    session.status = "scanning"
    session.status_detail = f"Opening {session.url}…"

    _, context = await launch_browser(headless=True)
    try:
        page, fields = await open_and_scan(session.url, context)
    except Exception as e:
        session.status = "error"
        session.error_msg = f"Could not open URL: {e}"
        return

    # Screenshot of the empty/scanned form
    try:
        raw = await take_screenshot(page)
        session.screenshot_b64 = base64.b64encode(raw).decode()
    except Exception:
        pass

    session.fields = [_f2d(f) for f in fields]
    session.status_detail = f"Found {len(fields)} fields — mapping with Claude…"

    # ---- 4. Map fields with Claude -----------------------------------------
    session.status = "mapping"
    try:
        instructions = claude_map_fields(fields, profile, session.resume_text)
    except Exception as e:
        session.status = "error"
        session.error_msg = f"Mapping failed: {e}"
        return

    session.instructions = [instruction_to_dict(i) for i in instructions]

    # ---- 5. Signal Flask: ready for human review ---------------------------
    session.status = "reviewing"
    session.status_detail = ""

    # Block until Flask sets decision_event after user submits the review form
    await asyncio.get_event_loop().run_in_executor(None, session.decision_event.wait)

    decision = session.decision
    if decision.get("action") == "reject":
        session.status = "rejected"
        return

    # ---- 6. Apply learning-loop saves to a copy of profile_json ------------
    updated_profile = dict(session.profile_json)
    saves: list[dict] = decision.get("saves", [])
    if saves:
        sa = dict(updated_profile.get("standard_answers", {}))
        for item in saves:
            key, value = item.get("key", ""), item.get("value", "")
            if key and value:
                sa[key] = value
                print(f"[session {session.session_id}] +profile: {key!r} = {value!r}")
        updated_profile["standard_answers"] = sa
    session.updated_profile_json = updated_profile

    # ---- 7. Fill form (only reachable after explicit approval) -------------
    session.status = "filling"
    updated_instructions = [
        dict_to_instruction(d) for d in decision.get("instructions", session.instructions)
    ]
    to_fill = [i for i in updated_instructions if i.value.strip()]
    await fill_fields(page, to_fill)

    # Post-fill screenshot — shown on the done page
    try:
        raw = await take_screenshot(page,
            out_path=Path("screenshots") / f"{session.session_id}_filled.png")
        session.filled_screenshot_b64 = base64.b64encode(raw).decode()
    except Exception:
        pass

    # ---- 8. SUBMIT — only reachable after approve --------------------------
    try:
        await submit_form(page)
    except Exception as e:
        session.status = "error"
        session.error_msg = f"Submit failed: {e}. Use the browser to submit manually."
        return

    session.status = "done"


# ---------------------------------------------------------------------------
# Resume text extraction helper (uses Claude document API)
# ---------------------------------------------------------------------------

async def _extract_resume_text(pdf_bytes: bytes) -> str:
    """Send PDF bytes to Claude and return the plain-text transcription."""
    import anthropic
    b64 = base64.standard_b64encode(pdf_bytes).decode()
    client = anthropic.Anthropic()
    response = client.messages.create(
        model="claude-opus-4-7",
        max_tokens=4096,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": b64},
                },
                {
                    "type": "text",
                    "text": (
                        "Return the complete verbatim plain-text content of this resume, "
                        "preserving section headings and bullet points. "
                        "Output only the resume text, nothing else."
                    ),
                },
            ],
        }],
    )
    return response.content[0].text.strip()


# Alias used in this module
def _f2d(f) -> dict:
    from src.browser import field_to_dict
    return field_to_dict(f)
