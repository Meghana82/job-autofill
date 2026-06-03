"""Flask review page — shown between map_fields and apply_and_submit.

The page is served on http://localhost:5001 while the LangGraph graph is
paused at interrupt().  When the user submits the form, Flask calls
loop.call_soon_threadsafe() to signal the asyncio event in main.py, which
then resumes the graph with the user's decision.

Layout
------
  ⚠ Needs Your Input        (unknown fields — red, shown first)
  📋 Inferred from Resume   (inferred fields — amber, shown second)
  ✓ Confident Matches       (confident fields — green, collapsed)
  Screenshot preview
  [Approve & Submit]  [Reject]
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from flask import Flask, render_template_string, request

# ---------------------------------------------------------------------------
# Shared state between async main loop and Flask thread
# ---------------------------------------------------------------------------

_app_state: dict[str, Any] = {
    "instructions": [],   # list[dict] — FillInstruction as dicts
    "screenshot_b64": "",
    "url": "",
}
_loop: asyncio.AbstractEventLoop | None = None
_ready_event: asyncio.Event | None = None
_decision: dict = {}

flask_app = Flask(__name__)
flask_app.secret_key = "local-review-only"


def init_review(
    instructions: list[dict],
    screenshot_b64: str,
    url: str,
    loop: asyncio.AbstractEventLoop,
    ready_event: asyncio.Event,
) -> None:
    """Load data and wire up the asyncio event before starting the server."""
    global _loop, _ready_event
    _app_state["instructions"] = instructions
    _app_state["screenshot_b64"] = screenshot_b64
    _app_state["url"] = url
    _loop = loop
    _ready_event = ready_event


def start_in_thread(port: int = 5001) -> threading.Thread:
    """Start Flask in a daemon thread and return it."""
    t = threading.Thread(
        target=lambda: flask_app.run(port=port, debug=False, use_reloader=False),
        daemon=True,
    )
    t.start()
    return t


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@flask_app.get("/review")
def review_page():
    instrs = _app_state["instructions"]
    unknowns  = [i for i in instrs if i["status"] == "unknown"]
    inferreds = [i for i in instrs if i["status"] == "inferred"]
    confidents = [i for i in instrs if i["status"] == "confident"]

    return render_template_string(
        _REVIEW_TEMPLATE,
        unknowns=unknowns,
        inferreds=inferreds,
        confidents=confidents,
        screenshot_b64=_app_state["screenshot_b64"],
        url=_app_state["url"],
        all_instrs=instrs,
        enumerate=enumerate,
    )


@flask_app.post("/submit")
def handle_submit():
    global _decision
    form = request.form
    action = form.get("action", "reject")

    instrs = _app_state["instructions"]
    updated_instructions = []
    saves: list[dict] = []

    for i, instr in enumerate(instrs):
        val_key = f"val_{i}"
        new_value = form.get(val_key, instr.get("value", ""))

        updated = dict(instr)
        updated["value"] = new_value
        # If the user typed something into an unknown field, upgrade status
        if instr["status"] == "unknown" and new_value.strip():
            updated["status"] = "inferred"
            updated["source"] = "user input"
            updated["confidence"] = 1.0
        updated_instructions.append(updated)

        # Learning loop: check if "save to profile" is ticked
        if form.get(f"save_{i}"):
            profile_key = form.get(f"savekey_{i}", "").strip()
            if profile_key and new_value.strip():
                saves.append({"key": profile_key, "value": new_value})

    _decision = {
        "action": action,
        "instructions": updated_instructions,
        "saves": saves,
    }

    # Signal the asyncio event from this sync Flask thread
    if _loop and _ready_event:
        _loop.call_soon_threadsafe(_ready_event.set)

    if action == "approve":
        return _SUBMITTED_PAGE.replace("{{ACTION}}", "Approved — filling and submitting the form…")
    return _SUBMITTED_PAGE.replace("{{ACTION}}", "Rejected — the application was not submitted.")


def get_decision() -> dict:
    return _decision


# ---------------------------------------------------------------------------
# HTML templates (embedded — no templates/ directory needed)
# ---------------------------------------------------------------------------

_REVIEW_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Application Review</title>
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: #f8fafc; color: #1e293b; padding: 24px; }
  h1 { font-size: 1.4rem; font-weight: 700; margin-bottom: 4px; }
  .url { font-size: .8rem; color: #64748b; margin-bottom: 20px;
         word-break: break-all; }
  /* Summary bar */
  .summary { display: flex; gap: 12px; margin-bottom: 24px; flex-wrap: wrap; }
  .badge { padding: 4px 12px; border-radius: 20px; font-size: .78rem;
           font-weight: 600; }
  .badge-unknown  { background: #fee2e2; color: #991b1b; }
  .badge-inferred { background: #fef3c7; color: #92400e; }
  .badge-confident { background: #dcfce7; color: #166534; }
  /* Sections */
  section { margin-bottom: 28px; }
  section h2 { font-size: 1rem; font-weight: 600; margin-bottom: 12px;
               padding-bottom: 6px; border-bottom: 1px solid #e2e8f0; }
  .h2-unknown  { color: #b91c1c; }
  .h2-inferred { color: #b45309; }
  .h2-confident { color: #15803d; }
  /* Field cards */
  .field { background: #fff; border-radius: 8px; padding: 14px 16px;
           margin-bottom: 10px; border-left: 4px solid #e2e8f0;
           box-shadow: 0 1px 3px rgba(0,0,0,.06); }
  .field-unknown  { border-left-color: #ef4444; }
  .field-inferred { border-left-color: #f59e0b; }
  .field-confident { border-left-color: #22c55e; }
  .field-label { font-weight: 600; font-size: .88rem; margin-bottom: 6px; }
  .field-meta { font-size: .75rem; color: #64748b; margin-bottom: 8px; }
  .field-meta .source { font-style: italic; }
  .field input[type=text], .field textarea, .field select {
    width: 100%; padding: 7px 10px; border: 1px solid #cbd5e1;
    border-radius: 6px; font-size: .88rem; font-family: inherit; }
  .field textarea { min-height: 80px; resize: vertical; }
  .conf-bar { height: 4px; border-radius: 2px; background: #e2e8f0;
              margin-top: 6px; overflow: hidden; }
  .conf-fill { height: 100%; border-radius: 2px; }
  .conf-high   { background: #22c55e; }
  .conf-mid    { background: #f59e0b; }
  .conf-low    { background: #ef4444; }
  /* Save-to-profile */
  .save-row { display: flex; align-items: center; gap: 8px;
              margin-top: 10px; flex-wrap: wrap; }
  .save-row label { font-size: .78rem; color: #475569; cursor: pointer; }
  .save-row input[type=text] { width: auto; flex: 1; min-width: 140px;
                                padding: 4px 8px; font-size: .78rem; }
  /* Details / collapse */
  details summary { cursor: pointer; font-size: 1rem; font-weight: 600;
                    padding: 8px 0; color: #15803d; }
  details summary::-webkit-details-marker { color: #22c55e; }
  details[open] summary { margin-bottom: 12px; }
  /* Screenshot */
  .screenshot-wrap { margin: 28px 0; }
  .screenshot-wrap h2 { font-size: 1rem; font-weight: 600; margin-bottom: 10px; }
  .screenshot-wrap img { max-width: 100%; border: 1px solid #e2e8f0;
                          border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,.1); }
  /* Action bar */
  .actions { position: sticky; bottom: 0; background: rgba(248,250,252,.95);
             backdrop-filter: blur(6px); padding: 16px 0;
             border-top: 1px solid #e2e8f0; display: flex; gap: 12px;
             flex-wrap: wrap; align-items: center; }
  .btn { padding: 10px 24px; border-radius: 8px; border: none; font-size: .9rem;
         font-weight: 600; cursor: pointer; }
  .btn-approve { background: #16a34a; color: #fff; }
  .btn-approve:hover { background: #15803d; }
  .btn-reject  { background: #fff; color: #b91c1c;
                 border: 1px solid #fca5a5; }
  .btn-reject:hover { background: #fee2e2; }
  .action-note { font-size: .78rem; color: #94a3b8; }
</style>
</head>
<body>

<h1>Job Application Review</h1>
<div class="url">{{ url }}</div>

<div class="summary">
  {% set u = unknowns|length %}
  {% set n = inferreds|length %}
  {% set c = confidents|length %}
  {% if u %}<span class="badge badge-unknown">⚠ {{ u }} needs input</span>{% endif %}
  {% if n %}<span class="badge badge-inferred">📋 {{ n }} inferred</span>{% endif %}
  {% if c %}<span class="badge badge-confident">✓ {{ c }} confident</span>{% endif %}
</div>

<form method="POST" action="/submit">

  {# ---- UNKNOWN fields ---- #}
  {% if unknowns %}
  <section>
    <h2 class="h2-unknown">⚠ Needs Your Input</h2>
    {% for instr in unknowns %}
    {% set idx = all_instrs.index(instr) %}
    <div class="field field-unknown">
      <div class="field-label">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">
        <span class="source">{{ instr.reasoning or "No match found in profile or resume." }}</span>
      </div>
      {% if instr.field.field_type == "textarea" %}
        <textarea name="val_{{ idx }}" rows="3">{{ instr.value }}</textarea>
      {% elif instr.field.options %}
        <select name="val_{{ idx }}">
          <option value="">— select —</option>
          {% for opt in instr.field.options %}
          <option value="{{ opt }}" {% if opt == instr.value %}selected{% endif %}>{{ opt }}</option>
          {% endfor %}
        </select>
      {% else %}
        <input type="text" name="val_{{ idx }}" value="{{ instr.value }}"
               placeholder="Type your answer…">
      {% endif %}
      <div class="conf-bar"><div class="conf-fill conf-low" style="width:0%"></div></div>
      {# Learning loop: save-to-profile #}
      <div class="save-row">
        <input type="checkbox" id="save_{{ idx }}" name="save_{{ idx }}">
        <label for="save_{{ idx }}">Save to profile as:</label>
        <input type="text" name="savekey_{{ idx }}"
               value="{{ instr.field.name or instr.field.label }}"
               placeholder="profile key">
      </div>
    </div>
    {% endfor %}
  </section>
  {% endif %}

  {# ---- INFERRED fields ---- #}
  {% if inferreds %}
  <section>
    <h2 class="h2-inferred">📋 Inferred from Resume — Please Review</h2>
    {% for instr in inferreds %}
    {% set idx = all_instrs.index(instr) %}
    {% set conf_pct = (instr.confidence * 100)|int %}
    {% set conf_cls = "conf-mid" if instr.confidence >= 0.5 else "conf-low" %}
    <div class="field field-inferred">
      <div class="field-label">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">
        <span class="source">{{ instr.source }}</span>
        &nbsp;·&nbsp; confidence {{ conf_pct }}%
        &nbsp;·&nbsp; <em>{{ instr.reasoning }}</em>
      </div>
      {% if instr.field.field_type == "textarea" %}
        <textarea name="val_{{ idx }}">{{ instr.value }}</textarea>
      {% elif instr.field.options %}
        <select name="val_{{ idx }}">
          {% for opt in instr.field.options %}
          <option value="{{ opt }}" {% if opt == instr.value %}selected{% endif %}>{{ opt }}</option>
          {% endfor %}
        </select>
      {% else %}
        <input type="text" name="val_{{ idx }}" value="{{ instr.value }}">
      {% endif %}
      <div class="conf-bar">
        <div class="conf-fill {{ conf_cls }}" style="width:{{ conf_pct }}%"></div>
      </div>
      <div class="save-row">
        <input type="checkbox" id="save_{{ idx }}" name="save_{{ idx }}">
        <label for="save_{{ idx }}">Save to profile as:</label>
        <input type="text" name="savekey_{{ idx }}"
               value="{{ instr.field.name or instr.field.label }}"
               placeholder="profile key">
      </div>
    </div>
    {% endfor %}
  </section>
  {% endif %}

  {# ---- CONFIDENT fields (collapsible) ---- #}
  {% if confidents %}
  <details>
    <summary>✓ Confident Matches ({{ confidents|length }})</summary>
    {% for instr in confidents %}
    {% set idx = all_instrs.index(instr) %}
    <div class="field field-confident">
      <div class="field-label">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">
        <span class="source">{{ instr.source }}</span>
        &nbsp;·&nbsp; confidence {{ (instr.confidence * 100)|int }}%
      </div>
      {% if instr.field.field_type == "textarea" %}
        <textarea name="val_{{ idx }}">{{ instr.value }}</textarea>
      {% elif instr.field.options %}
        <select name="val_{{ idx }}">
          {% for opt in instr.field.options %}
          <option value="{{ opt }}" {% if opt == instr.value %}selected{% endif %}>{{ opt }}</option>
          {% endfor %}
        </select>
      {% else %}
        <input type="text" name="val_{{ idx }}" value="{{ instr.value }}">
      {% endif %}
    </div>
    {% endfor %}
  </details>
  {% endif %}

  {# ---- Screenshot ---- #}
  {% if screenshot_b64 %}
  <div class="screenshot-wrap">
    <h2>Form State (screenshot)</h2>
    <img src="data:image/png;base64,{{ screenshot_b64 }}" alt="form screenshot">
  </div>
  {% endif %}

  {# ---- Action bar ---- #}
  <div class="actions">
    <button class="btn btn-approve" type="submit" name="action" value="approve">
      ✓ Approve &amp; Submit
    </button>
    <button class="btn btn-reject" type="submit" name="action" value="reject">
      ✗ Reject
    </button>
    <span class="action-note">
      Edit any field above before approving. The form is only submitted after Approve.
    </span>
  </div>

</form>
</body>
</html>"""


_SUBMITTED_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><title>Done</title>
<style>
  body { font-family: -apple-system, sans-serif; display: flex; align-items: center;
         justify-content: center; height: 100vh; background: #f8fafc; }
  .card { background: #fff; padding: 40px 48px; border-radius: 12px;
          box-shadow: 0 4px 20px rgba(0,0,0,.08); text-align: center; }
  h1 { font-size: 1.2rem; color: #1e293b; }
</style>
</head>
<body><div class="card"><h1>{{ACTION}}</h1>
<p style="margin-top:12px;color:#64748b;font-size:.85rem">
  You can close this tab.</p></div></body></html>"""
