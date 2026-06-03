"""Public-facing Flask web app — wraps the entire autofill pipeline.

Routes
------
GET  /                   Landing page (upload form)
POST /start              Create session, start background thread
GET  /status/<id>        Polling page — auto-refreshes until review is ready
GET  /review/<id>        Human review page (edit fields, approve/reject)
POST /review/<id>        Handle decision
GET  /done/<id>          Completion page with screenshot + updated profile download
GET  /profile/<id>       Download updated profile.json (with learning-loop saves)

Run locally
-----------
    python -m src.web_app

Deployed (Railway / Render / Fly)
----------------------------------
    gunicorn src.web_app:app --bind 0.0.0.0:$PORT --workers 1 --timeout 300
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from flask import (
    Flask,
    redirect,
    render_template_string,
    request,
    Response,
    url_for,
)

load_dotenv(Path(__file__).parent.parent / ".env")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "change-me-in-production")

# Optional simple PIN to prevent unauthorised use when shared publicly
_ACCESS_PIN = os.getenv("ACCESS_PIN", "")   # leave blank to disable


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------

def _pin_ok() -> bool:
    if not _ACCESS_PIN:
        return True
    return request.cookies.get("pin") == _ACCESS_PIN


def _pin_gate():
    """Return a redirect to /login if PIN is set and not yet provided."""
    if not _pin_ok():
        return redirect(url_for("login", next=request.path))
    return None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/login")
def login():
    return render_template_string(_LOGIN_HTML, error=False)


@app.post("/login")
def do_login():
    pin = request.form.get("pin", "")
    next_url = request.args.get("next", "/")
    if pin == _ACCESS_PIN:
        resp = redirect(next_url)
        resp.set_cookie("pin", pin, max_age=60 * 60 * 24 * 7)   # 1 week
        return resp
    return render_template_string(_LOGIN_HTML, error=True)


@app.get("/")
def index():
    if gate := _pin_gate(): return gate
    return render_template_string(_LANDING_HTML)


@app.post("/start")
def start():
    if gate := _pin_gate(): return gate

    url = request.form.get("url", "").strip()
    profile_file = request.files.get("profile")
    resume_file  = request.files.get("resume")

    # Validate
    errors = []
    if not url:
        errors.append("Job application URL is required.")
    if not profile_file or profile_file.filename == "":
        errors.append("profile.json is required.")

    if errors:
        return render_template_string(_LANDING_HTML, errors=errors)

    try:
        profile_json = json.load(profile_file)
    except Exception:
        return render_template_string(_LANDING_HTML,
            errors=["profile.json is not valid JSON."])

    resume_bytes = resume_file.read() if resume_file and resume_file.filename else b""

    from src.session_manager import create_session, launch_session_thread
    session = create_session(url, profile_json, resume_bytes)
    launch_session_thread(session)

    return redirect(url_for("status", sid=session.session_id))


@app.get("/status/<sid>")
def status(sid: str):
    if gate := _pin_gate(): return gate
    from src.session_manager import get_session
    s = get_session(sid)
    if s is None:
        return "Session not found.", 404
    if s.status == "reviewing":
        return redirect(url_for("review", sid=sid))
    if s.status in ("done", "rejected", "error"):
        return redirect(url_for("done", sid=sid))
    return render_template_string(_STATUS_HTML, session=s)


@app.get("/review/<sid>")
def review(sid: str):
    if gate := _pin_gate(): return gate
    from src.session_manager import get_session
    s = get_session(sid)
    if s is None:
        return "Session not found.", 404
    if s.status != "reviewing":
        return redirect(url_for("status", sid=sid))

    instrs = s.instructions
    unknowns   = [i for i in instrs if i["status"] == "unknown"]
    inferreds  = [i for i in instrs if i["status"] == "inferred"]
    confidents = [i for i in instrs if i["status"] == "confident"]

    return render_template_string(
        _REVIEW_HTML,
        sid=sid,
        url=s.url,
        unknowns=unknowns,
        inferreds=inferreds,
        confidents=confidents,
        all_instrs=instrs,
        screenshot_b64=s.screenshot_b64,
    )


@app.post("/review/<sid>")
def handle_review(sid: str):
    if gate := _pin_gate(): return gate
    from src.session_manager import get_session
    s = get_session(sid)
    if s is None:
        return "Session not found.", 404

    form   = request.form
    action = form.get("action", "reject")
    instrs = s.instructions

    updated: list[dict] = []
    saves:   list[dict] = []

    for i, instr in enumerate(instrs):
        new_val = form.get(f"val_{i}", instr.get("value", ""))
        entry   = dict(instr)
        entry["value"] = new_val
        if instr["status"] == "unknown" and new_val.strip():
            entry["status"]     = "inferred"
            entry["source"]     = "user input"
            entry["confidence"] = 1.0
        updated.append(entry)

        if form.get(f"save_{i}"):
            key = form.get(f"savekey_{i}", "").strip()
            if key and new_val.strip():
                saves.append({"key": key, "value": new_val})

    s.decision = {"action": action, "instructions": updated, "saves": saves}
    s.decision_event.set()   # unblocks the background thread

    return redirect(url_for("done", sid=sid))


@app.get("/done/<sid>")
def done(sid: str):
    if gate := _pin_gate(): return gate
    from src.session_manager import get_session
    import time
    s = get_session(sid)
    if s is None:
        return "Session not found.", 404

    # Wait up to 30 s for filling/submitting to complete
    for _ in range(30):
        if s.status in ("done", "rejected", "error"):
            break
        time.sleep(1)

    has_updated_profile = bool(s.updated_profile_json)
    return render_template_string(
        _DONE_HTML,
        session=s,
        has_updated_profile=has_updated_profile,
        sid=sid,
    )


@app.get("/profile/<sid>")
def download_profile(sid: str):
    """Download the updated profile.json with any learning-loop answers saved."""
    if gate := _pin_gate(): return gate
    from src.session_manager import get_session
    s = get_session(sid)
    if s is None or not s.updated_profile_json:
        return "No updated profile available.", 404
    data = json.dumps(s.updated_profile_json, indent=2, ensure_ascii=False)
    return Response(
        data,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=profile.json"},
    )


# ---------------------------------------------------------------------------
# HTML Templates
# ---------------------------------------------------------------------------

_BASE_CSS = """
<style>
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       background: #f8fafc; color: #1e293b; min-height: 100vh; }
.container { max-width: 680px; margin: 0 auto; padding: 48px 24px; }
h1 { font-size: 1.6rem; font-weight: 700; margin-bottom: 8px; }
.sub { color: #64748b; font-size: .9rem; margin-bottom: 32px; line-height: 1.5; }
.card { background: #fff; border-radius: 12px; padding: 28px 32px;
        box-shadow: 0 1px 6px rgba(0,0,0,.08); margin-bottom: 20px; }
.field { margin-bottom: 20px; }
.field label { display: block; font-weight: 600; font-size: .85rem;
               margin-bottom: 6px; color: #374151; }
.field small { display: block; font-size: .75rem; color: #94a3b8; margin-top: 4px; }
input[type=url], input[type=text], input[type=password], input[type=file] {
    width: 100%; padding: 9px 12px; border: 1px solid #cbd5e1;
    border-radius: 8px; font-size: .9rem; font-family: inherit; }
input[type=file] { padding: 6px; }
.btn { display: inline-block; padding: 11px 28px; border-radius: 8px; border: none;
       font-size: .92rem; font-weight: 600; cursor: pointer; text-decoration: none; }
.btn-primary { background: #2563eb; color: #fff; }
.btn-primary:hover { background: #1d4ed8; }
.btn-success { background: #16a34a; color: #fff; }
.btn-success:hover { background: #15803d; }
.btn-danger  { background: #fff; color: #b91c1c; border: 1px solid #fca5a5; }
.btn-danger:hover { background: #fee2e2; }
.btn-ghost   { background: #f1f5f9; color: #475569; border: 1px solid #e2e8f0; }
.errors { background: #fee2e2; border-left: 4px solid #ef4444;
          border-radius: 8px; padding: 14px 16px; margin-bottom: 20px; }
.errors li { font-size: .88rem; color: #991b1b; margin-left: 16px; }
</style>
"""

_LOGIN_HTML = _BASE_CSS + """
<div class="container">
  <div class="card" style="margin-top:80px">
    <h1>🔐 Access Required</h1>
    <p class="sub">Enter the PIN to use the autofill tool.</p>
    {% if error %}
    <div class="errors"><li>Incorrect PIN — try again.</li></div>
    {% endif %}
    <form method="POST">
      <div class="field">
        <label>PIN</label>
        <input type="password" name="pin" autofocus placeholder="Enter PIN">
      </div>
      <button class="btn btn-primary" type="submit">Unlock →</button>
    </form>
  </div>
</div>
"""

_LANDING_HTML = _BASE_CSS + """
<div class="container">
  <h1>🤖 Job Application Autofill</h1>
  <p class="sub">
    Paste a job URL, upload your profile and resume — Claude fills the form,
    you review every field before anything is submitted.
  </p>

  {% if errors is defined and errors %}
  <div class="errors"><ul>{% for e in errors %}<li>{{ e }}</li>{% endfor %}</ul></div>
  {% endif %}

  <div class="card">
    <form method="POST" action="/start" enctype="multipart/form-data">
      <div class="field">
        <label>Job Application URL *</label>
        <input type="url" name="url" required
               placeholder="https://jobs.greenhouse.io/company/role">
      </div>
      <div class="field">
        <label>Your Profile (profile.json) *</label>
        <input type="file" name="profile" accept=".json" required>
        <small>Download profile.example.json from the repo, fill in your details, upload here.</small>
      </div>
      <div class="field">
        <label>Resume PDF <span style="font-weight:400;color:#94a3b8">(optional — improves free-text answers)</span></label>
        <input type="file" name="resume" accept=".pdf">
      </div>
      <button class="btn btn-primary" type="submit">Start Application →</button>
    </form>
  </div>

  <p style="font-size:.78rem;color:#94a3b8;margin-top:16px">
    Your profile and resume are processed in memory only and not stored permanently.
  </p>
</div>
"""

_STATUS_HTML = _BASE_CSS + """
<meta http-equiv="refresh" content="3">
<div class="container" style="text-align:center;padding-top:100px">
  <div style="font-size:2.5rem;margin-bottom:16px">⏳</div>
  <h1>{{ {"starting":"Starting up…","scanning":"Scanning the form…",
           "mapping":"Mapping fields with Claude…"}.get(session.status, session.status + "…") }}</h1>
  <p class="sub" style="margin-top:8px">{{ session.status_detail }}</p>
  <p style="font-size:.78rem;color:#cbd5e1;margin-top:32px">Auto-refreshing every 3 seconds…</p>
</div>
"""

# ---- Review page (same logic as local review_app.py, adapted for /review/<sid>) ----
_REVIEW_HTML = _BASE_CSS + """
<style>
.field-card { background:#fff; border-radius:8px; padding:14px 16px; margin-bottom:10px;
              border-left:4px solid #e2e8f0; box-shadow:0 1px 3px rgba(0,0,0,.06); }
.field-unknown  { border-left-color:#ef4444; }
.field-inferred { border-left-color:#f59e0b; }
.field-confident{ border-left-color:#22c55e; }
.field-lbl { font-weight:600; font-size:.88rem; margin-bottom:6px; }
.field-meta{ font-size:.75rem; color:#64748b; margin-bottom:8px; font-style:italic; }
.field-card input[type=text], .field-card textarea, .field-card select {
  width:100%; padding:7px 10px; border:1px solid #cbd5e1; border-radius:6px;
  font-size:.88rem; font-family:inherit; }
.field-card textarea { min-height:72px; resize:vertical; }
.conf-bar { height:4px; border-radius:2px; background:#e2e8f0; margin-top:6px; overflow:hidden; }
.conf-fill { height:100%; border-radius:2px; }
.c-hi{background:#22c55e} .c-mid{background:#f59e0b} .c-lo{background:#ef4444}
.save-row { display:flex; align-items:center; gap:8px; margin-top:10px; flex-wrap:wrap; }
.save-row label { font-size:.78rem; color:#475569; cursor:pointer; }
.save-row input[type=text] { width:auto; flex:1; min-width:120px; padding:4px 8px; font-size:.78rem; }
.badge { display:inline-block; padding:3px 10px; border-radius:20px; font-size:.75rem; font-weight:600; }
.b-unk{background:#fee2e2;color:#991b1b} .b-inf{background:#fef3c7;color:#92400e} .b-con{background:#dcfce7;color:#166534}
.sticky-bar { position:sticky; bottom:0; background:rgba(248,250,252,.95); backdrop-filter:blur(6px);
              padding:14px 0; border-top:1px solid #e2e8f0; display:flex; gap:12px; flex-wrap:wrap; align-items:center; }
.note { font-size:.76rem; color:#94a3b8; }
details summary { cursor:pointer; font-size:.95rem; font-weight:600; padding:8px 0; color:#15803d; }
details[open] summary { margin-bottom:12px; }
section h2 { font-size:.95rem; font-weight:600; margin-bottom:12px;
             padding-bottom:6px; border-bottom:1px solid #e2e8f0; }
</style>

<div class="container" style="max-width:760px">
  <h1>Review Your Application</h1>
  <p class="sub" style="word-break:break-all">{{ url }}</p>

  <div style="display:flex;gap:10px;margin-bottom:24px;flex-wrap:wrap">
    {% if unknowns  %}<span class="badge b-unk">⚠ {{ unknowns|length  }} needs input</span>{% endif %}
    {% if inferreds %}<span class="badge b-inf">📋 {{ inferreds|length }} inferred</span>{% endif %}
    {% if confidents%}<span class="badge b-con">✓ {{ confidents|length}} confident</span>{% endif %}
  </div>

  <form method="POST" action="/review/{{ sid }}">

    {% macro field_input(instr, idx) %}
      {% if instr.field.field_type == "textarea" %}
        <textarea name="val_{{ idx }}">{{ instr.value }}</textarea>
      {% elif instr.field.options %}
        <select name="val_{{ idx }}">
          {% for opt in instr.field.options %}
          <option value="{{ opt }}" {% if opt == instr.value %}selected{% endif %}>{{ opt }}</option>
          {% endfor %}
        </select>
      {% else %}
        <input type="text" name="val_{{ idx }}" value="{{ instr.value }}"
               placeholder="{% if instr.status == 'unknown' %}Type your answer…{% endif %}">
      {% endif %}
    {% endmacro %}

    {% macro save_row(instr, idx) %}
    <div class="save-row">
      <input type="checkbox" id="sv{{ idx }}" name="save_{{ idx }}">
      <label for="sv{{ idx }}">Save to profile as:</label>
      <input type="text" name="savekey_{{ idx }}"
             value="{{ instr.field.name or instr.field.label }}" placeholder="key">
    </div>
    {% endmacro %}

    {% if unknowns %}
    <section><h2 style="color:#b91c1c">⚠ Needs Your Input</h2>
    {% for instr in unknowns %}{% set idx = all_instrs.index(instr) %}
    <div class="field-card field-unknown">
      <div class="field-lbl">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">{{ instr.reasoning or "Not found in profile or resume." }}</div>
      {{ field_input(instr, idx) }}
      <div class="conf-bar"><div class="conf-fill c-lo" style="width:0%"></div></div>
      {{ save_row(instr, idx) }}
    </div>
    {% endfor %}</section>
    {% endif %}

    {% if inferreds %}
    <section><h2 style="color:#b45309">📋 Inferred from Resume — Please Review</h2>
    {% for instr in inferreds %}{% set idx = all_instrs.index(instr) %}
    {% set pct = (instr.confidence*100)|int %}
    <div class="field-card field-inferred">
      <div class="field-lbl">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">{{ instr.source }} · {{ pct }}% · {{ instr.reasoning }}</div>
      {{ field_input(instr, idx) }}
      <div class="conf-bar"><div class="conf-fill {% if pct>=60 %}c-mid{% else %}c-lo{% endif %}"
           style="width:{{ pct }}%"></div></div>
      {{ save_row(instr, idx) }}
    </div>
    {% endfor %}</section>
    {% endif %}

    {% if confidents %}
    <details><summary>✓ Confident Matches ({{ confidents|length }}) — click to expand / edit</summary>
    {% for instr in confidents %}{% set idx = all_instrs.index(instr) %}
    <div class="field-card field-confident">
      <div class="field-lbl">{{ instr.field.label or instr.field.name }}</div>
      <div class="field-meta">{{ instr.source }} · {{ (instr.confidence*100)|int }}%</div>
      {{ field_input(instr, idx) }}
    </div>
    {% endfor %}</details>
    {% endif %}

    {% if screenshot_b64 %}
    <div style="margin:28px 0">
      <h2 style="font-size:.95rem;font-weight:600;margin-bottom:10px">Form Screenshot (scanned state)</h2>
      <img src="data:image/png;base64,{{ screenshot_b64 }}" style="max-width:100%;border-radius:8px;border:1px solid #e2e8f0">
    </div>
    {% endif %}

    <div class="sticky-bar">
      <button class="btn btn-success" type="submit" name="action" value="approve">✓ Approve &amp; Submit</button>
      <button class="btn btn-danger"  type="submit" name="action" value="reject">✗ Reject</button>
      <span class="note">Edit any field before approving. Nothing submits until you click Approve.</span>
    </div>
  </form>
</div>
"""

_DONE_HTML = _BASE_CSS + """
<div class="container" style="text-align:center;padding-top:60px">
  {% if session.status == "done" %}
    <div style="font-size:3rem;margin-bottom:16px">✅</div>
    <h1>Application Submitted!</h1>
    <p class="sub">The form was filled and submitted successfully.</p>
  {% elif session.status == "rejected" %}
    <div style="font-size:3rem;margin-bottom:16px">🚫</div>
    <h1>Application Rejected</h1>
    <p class="sub">Nothing was submitted. You can close this tab.</p>
  {% elif session.status == "error" %}
    <div style="font-size:3rem;margin-bottom:16px">⚠️</div>
    <h1>Something went wrong</h1>
    <p class="sub" style="color:#b91c1c">{{ session.error_msg }}</p>
  {% else %}
    <div style="font-size:3rem;margin-bottom:16px">⏳</div>
    <h1>Processing…</h1>
    <meta http-equiv="refresh" content="2">
  {% endif %}

  {% if session.filled_screenshot_b64 %}
  <div style="margin:32px auto;max-width:680px;text-align:left">
    <h2 style="font-size:.95rem;font-weight:600;margin-bottom:10px">Filled Form Screenshot</h2>
    <img src="data:image/png;base64,{{ session.filled_screenshot_b64 }}"
         style="max-width:100%;border-radius:8px;border:1px solid #e2e8f0">
  </div>
  {% endif %}

  <div style="display:flex;gap:12px;justify-content:center;margin-top:24px;flex-wrap:wrap">
    <a href="/" class="btn btn-primary">← Apply to Another Job</a>
    {% if has_updated_profile %}
    <a href="/profile/{{ sid }}" class="btn btn-ghost">⬇ Download Updated profile.json</a>
    {% endif %}
  </div>

  {% if has_updated_profile %}
  <p style="font-size:.78rem;color:#94a3b8;margin-top:12px">
    Your answers to unknown fields have been saved — download the updated profile.json
    to use them next time.
  </p>
  {% endif %}
</div>
"""


# ---------------------------------------------------------------------------
# Dev entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5001))
    print(f"Starting web app on http://localhost:{port}")
    if _ACCESS_PIN:
        print(f"PIN protection: enabled")
    app.run(host="0.0.0.0", port=port, debug=False)
