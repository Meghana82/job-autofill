"""CLI entry point.

Usage
-----
    python -m src.main <job-application-url>

One-time setup (run once per machine, then edit profile.json):
    python -m src.import_resume          # parses resume.pdf → profile.json + resume.txt
"""

from __future__ import annotations

import asyncio
import sys
import time
import webbrowser
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")

REVIEW_PORT = 5001
REVIEW_URL = f"http://localhost:{REVIEW_PORT}/review"


async def run(url: str) -> None:
    # Late imports so .env is loaded first
    from langgraph.types import Command

    from src.graph import (
        AppState,
        build_graph,
        capture_pre_review_screenshot,
        cleanup,
    )
    from src.review_app import get_decision, init_review, start_in_thread

    # ---- Checkpointer -------------------------------------------------------
    try:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        async with AsyncSqliteSaver.from_conn_string("checkpoints.db") as checkpointer:
            await _run_with_checkpointer(url, checkpointer)
    except ImportError:
        # Fallback: in-memory (no resume across restarts, but functional)
        from langgraph.checkpoint.memory import MemorySaver
        checkpointer = MemorySaver()
        await _run_with_checkpointer(url, checkpointer)


async def _run_with_checkpointer(url: str, checkpointer) -> None:
    from langgraph.types import Command

    from src.graph import (
        AppState,
        build_graph,
        capture_pre_review_screenshot,
        cleanup,
    )
    from src.review_app import get_decision, init_review, start_in_thread

    graph = build_graph(checkpointer)
    thread_id = _session_id(url)
    config = {"configurable": {"thread_id": thread_id}}

    print(f"\n{'─'*60}")
    print(f"  Job Application Autofill")
    print(f"  URL       : {url}")
    print(f"  Session   : {thread_id}")
    print(f"{'─'*60}\n")

    initial_state: AppState = {
        "url": url,
        "profile_flat": {},
        "resume_text": "",
        "fields": [],
        "instructions": [],
        "decision": "",
        "screenshot_b64": "",
        "saves": [],
    }

    # ---- Phase 1: run until interrupt() at review_gate ---------------------
    result = await graph.ainvoke(initial_state, config)

    if "__interrupt__" not in result:
        print("[main] Graph completed without reaching the review gate.")
        return

    interrupt_val = result["__interrupt__"][0].value

    # Take screenshot of the scanned (but not yet filled) page
    screenshot_b64 = await capture_pre_review_screenshot()

    # ---- Start Flask review server -----------------------------------------
    loop = asyncio.get_running_loop()
    ready_event = asyncio.Event()

    init_review(
        instructions=interrupt_val["instructions"],
        screenshot_b64=screenshot_b64,
        url=url,
        loop=loop,
        ready_event=ready_event,
    )
    start_in_thread(port=REVIEW_PORT)

    # Small delay so Flask is up before the browser opens
    await asyncio.sleep(0.8)
    webbrowser.open(REVIEW_URL)

    print(f"\n[main] Review page: {REVIEW_URL}")
    print("[main] Approve or reject in the browser to continue.\n")

    # ---- Wait for user decision (non-blocking) ------------------------------
    await ready_event.wait()
    decision = get_decision()

    action = decision["action"]
    saves  = decision.get("saves", [])
    print(f"\n[main] Decision received: {action.upper()}")
    if saves:
        print(f"[main] Saving {len(saves)} answer(s) to profile.json")

    if action == "reject":
        print("[main] Application rejected — nothing submitted.")
        await cleanup()
        return

    # ---- Phase 2: resume graph → apply_and_submit --------------------------
    print("[main] Resuming graph → filling form and submitting…")
    await graph.ainvoke(Command(resume=decision), config)

    print("\n[main] Done.")
    await cleanup()


def _session_id(url: str) -> str:
    import hashlib
    return "session-" + hashlib.md5(url.encode()).hexdigest()[:8]


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python -m src.main <job-application-url>")
        print()
        print("One-time setup:")
        print("  cp profile.example.json profile.json   # fill in your details")
        print("  python -m src.import_resume            # parse resume.pdf")
        sys.exit(1)

    url = sys.argv[1]

    # Quick profile check before launching the browser
    try:
        from src.profile import load_profile
        p = load_profile()
        print(f"Profile: {p.personal.full_name} ({p.personal.email})")
    except FileNotFoundError as e:
        print(f"Error: {e}")
        sys.exit(1)

    asyncio.run(run(url))


if __name__ == "__main__":
    main()
