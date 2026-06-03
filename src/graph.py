"""LangGraph orchestration with interrupt-based human approval gate.

Flow
----
load_profile → open_and_scan → map_fields → review_gate ──approve──→ apply_and_submit → END
                                                          └──reject──→ END

The review_gate node calls interrupt(), which checkpoints state to SQLite and
returns control to main.py.  main.py starts Flask, waits for the user decision,
then calls graph.ainvoke(Command(resume=decision), config) to continue.

Because all of this runs inside a single asyncio.run() in main.py, the
Playwright browser window stays open across the interrupt/resume cycle.
Module-level _page holds the live Page reference between nodes.
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import TypedDict

from langgraph.graph import StateGraph, END
from langgraph.types import interrupt, Command

from src.browser import (
    BrowserContext,
    FillInstruction,
    FormField,
    close_browser,
    dict_to_field,
    dict_to_instruction,
    field_to_dict,
    fill_fields,
    instruction_to_dict,
    launch_browser,
    open_and_scan,
    submit_form,
    take_screenshot,
)
from src.mapper import map_fields as claude_map_fields
from src.profile import load_profile, load_resume_text, save_answer_to_profile

# ---------------------------------------------------------------------------
# Module-level browser state — survives across interrupt / resume
# ---------------------------------------------------------------------------

_browser_context: BrowserContext | None = None
_live_page = None   # playwright Page — kept open while Flask review is shown


# ---------------------------------------------------------------------------
# LangGraph state schema  (must be JSON-serialisable for SQLite checkpointer)
# ---------------------------------------------------------------------------

class AppState(TypedDict):
    url: str
    profile_flat: dict          # Profile.as_flat_dict()
    resume_text: str
    fields: list[dict]          # FormField serialised with dataclasses.asdict()
    instructions: list[dict]    # FillInstruction serialised (field nested)
    decision: str               # "approve" | "reject"
    screenshot_b64: str         # PNG bytes as base64 for the review page
    saves: list[dict]           # [{"key": ..., "value": ...}] from review page


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------

# Serialisation delegated to browser.py helpers
_field_to_dict  = field_to_dict
_dict_to_field  = dict_to_field
_instr_to_dict  = instruction_to_dict
_dict_to_instr  = dict_to_instruction


# ---------------------------------------------------------------------------
# Node 1 — load_profile
# ---------------------------------------------------------------------------

async def load_profile_node(state: AppState) -> dict:
    profile = load_profile()
    resume_text = load_resume_text()
    print(f"[graph] Profile loaded: {profile.personal.full_name}")
    if not resume_text:
        print("[graph] Warning: resume.txt not found — run python -m src.import_resume first")
    return {
        "profile_flat": profile.as_flat_dict(),
        "resume_text": resume_text,
    }


# ---------------------------------------------------------------------------
# Node 2 — open_and_scan
# ---------------------------------------------------------------------------

async def open_and_scan_node(state: AppState) -> dict:
    global _browser_context, _live_page

    if _browser_context is None:
        _, _browser_context = await launch_browser(headless=False)

    print(f"[graph] Opening {state['url']} …")
    _live_page, fields = await open_and_scan(state["url"], _browser_context)
    print(f"[graph] Detected {len(fields)} field(s)")

    return {"fields": [_field_to_dict(f) for f in fields]}


# ---------------------------------------------------------------------------
# Node 3 — map_fields
# ---------------------------------------------------------------------------

async def map_fields_node(state: AppState) -> dict:
    from src.profile import load_profile  # re-load in case import_resume updated it

    profile = load_profile()
    fields = [_dict_to_field(d) for d in state["fields"]]

    print(f"[graph] Sending {len(fields)} fields to Claude for mapping …")
    instructions = claude_map_fields(fields, profile, state["resume_text"])

    unknown = sum(1 for i in instructions if i.status == "unknown")
    inferred = sum(1 for i in instructions if i.status == "inferred")
    confident = sum(1 for i in instructions if i.status == "confident")
    print(f"[graph] Map result — unknown: {unknown}  inferred: {inferred}  confident: {confident}")

    return {"instructions": [_instr_to_dict(i) for i in instructions]}


# ---------------------------------------------------------------------------
# Node 4 — review_gate  (interrupt lives here)
# ---------------------------------------------------------------------------

def review_gate_node(state: AppState) -> dict:
    """Pause execution and hand control to the Flask review page.

    interrupt() checkpoints the full graph state to SQLite, then raises an
    internal exception that unwinds back to the caller (main.py).
    main.py starts the Flask server, waits for user input, then calls
    graph.ainvoke(Command(resume=decision), config) to continue from here.
    """
    # Take a pre-review screenshot while the page is in its current state
    screenshot_b64 = state.get("screenshot_b64", "")

    decision: dict = interrupt({
        "instructions": state["instructions"],
        "screenshot_b64": screenshot_b64,
        "url": state["url"],
    })

    # decision is whatever main.py passed to Command(resume=...)
    return {
        "decision":     decision["action"],
        "instructions": decision["instructions"],   # possibly edited by user
        "saves":        decision.get("saves", []),
    }


def _route_after_review(state: AppState) -> str:
    return "apply_and_submit" if state["decision"] == "approve" else END


# ---------------------------------------------------------------------------
# Node 5 — apply_and_submit  (only reachable after explicit approval)
# ---------------------------------------------------------------------------

async def apply_and_submit_node(state: AppState) -> dict:
    global _live_page

    # Persist any "save to profile" answers the user flagged in review
    for item in state.get("saves", []):
        key, value = item.get("key", ""), item.get("value", "")
        if key and value:
            save_answer_to_profile(key, value)
            print(f"[graph] Saved to profile: {key!r} = {value!r}")

    instructions = [_dict_to_instr(d) for d in state["instructions"]]

    # Filter out blanks (unknown fields the user didn't fill)
    to_fill = [i for i in instructions if i.value.strip()]

    print(f"[graph] Filling {len(to_fill)} field(s) …")
    await fill_fields(_live_page, to_fill)

    # Screenshot just before submit — this is what the review page showed
    screenshot_bytes = await take_screenshot(
        _live_page,
        out_path=Path("screenshots") / "pre_submit.png",
    )
    screenshot_b64 = base64.b64encode(screenshot_bytes).decode()
    print("[graph] Screenshot saved → screenshots/pre_submit.png")

    # ---- THE ONLY SUBMIT CALL — only reachable after approve ----
    await submit_form(_live_page)
    print("[graph] Form submitted.")

    return {"screenshot_b64": screenshot_b64}


# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------

def build_graph(checkpointer):
    builder = StateGraph(AppState)

    builder.add_node("load_profile",     load_profile_node)
    builder.add_node("open_and_scan",    open_and_scan_node)
    builder.add_node("map_fields",       map_fields_node)
    builder.add_node("review_gate",      review_gate_node)
    builder.add_node("apply_and_submit", apply_and_submit_node)

    builder.set_entry_point("load_profile")
    builder.add_edge("load_profile",     "open_and_scan")
    builder.add_edge("open_and_scan",    "map_fields")
    builder.add_edge("map_fields",       "review_gate")
    builder.add_conditional_edges("review_gate", _route_after_review)
    builder.add_edge("apply_and_submit", END)

    return builder.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# Screenshot helper — called by main.py before launching Flask
# ---------------------------------------------------------------------------

async def capture_pre_review_screenshot() -> str:
    """Take a screenshot of the current page state and return base64 PNG."""
    if _live_page is None:
        return ""
    try:
        data = await take_screenshot(_live_page, out_path=Path("screenshots") / "review.png")
        return base64.b64encode(data).decode()
    except Exception as e:
        print(f"[graph] Screenshot failed: {e}")
        return ""


async def cleanup() -> None:
    """Close browser after the session ends."""
    await close_browser()
