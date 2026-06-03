"""Browser automation: scan form fields, fill, screenshot, submit.

All public functions are async; call them from async LangGraph nodes or wrap
with asyncio.run() for quick scripts.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Page,
    Playwright,
)

FieldType = Literal[
    "text", "email", "tel", "number", "url", "password", "date",
    "textarea", "select", "radio", "checkbox", "file", "other",
]


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class FormField:
    label: str
    field_type: FieldType
    name: str       # name or id — stable identifier used by the mapper
    selector: str   # CSS selector to locate the element on the page
    options: list[str] = field(default_factory=list)   # select / radio choices
    required: bool = False
    placeholder: str = ""
    current_value: str = ""


MappingStatus = Literal["confident", "inferred", "unknown"]


@dataclass
class FillInstruction:
    """One field→value pair produced by the mapper, carried through to apply_and_submit."""
    field: FormField
    value: str          # empty string when status == "unknown"
    source: str         # profile key name, "inferred from resume", or "unknown"
    confidence: float   # 0.0–1.0
    status: MappingStatus = "confident"
    reasoning: str = ""  # mapper's explanation — shown in review UI
    save_to_profile: bool = False  # set True by review app when user checks the box


# ---------------------------------------------------------------------------
# Serialisation helpers (used by graph.py and session_manager.py)
# ---------------------------------------------------------------------------

import dataclasses as _dc  # local alias to avoid polluting the namespace


def field_to_dict(f: "FormField") -> dict:
    return _dc.asdict(f)


def dict_to_field(d: dict) -> "FormField":
    return FormField(**d)


def instruction_to_dict(i: "FillInstruction") -> dict:
    # _dc.asdict recurses into nested FormField automatically
    return _dc.asdict(i)


def dict_to_instruction(d: dict) -> "FillInstruction":
    d = dict(d)  # shallow copy so we don't mutate caller's data
    return FillInstruction(field=dict_to_field(d.pop("field")), **d)


# ---------------------------------------------------------------------------
# Browser lifecycle
# ---------------------------------------------------------------------------

_playwright_handle: Playwright | None = None
_browser_handle: Browser | None = None


async def launch_browser(headless: bool = False) -> tuple[Browser, BrowserContext]:
    """Start Chromium and return (browser, context). Call once per run."""
    global _playwright_handle, _browser_handle
    _playwright_handle = await async_playwright().start()
    _browser_handle = await _playwright_handle.chromium.launch(
        headless=headless,
        slow_mo=60,  # small delay so the user can watch fields being filled
    )
    context = await _browser_handle.new_context(
        viewport={"width": 1280, "height": 900},
        # Accept all cookies by default so application portals don't gate-keep
        accept_downloads=True,
    )
    return _browser_handle, context


async def close_browser() -> None:
    if _browser_handle:
        await _browser_handle.close()
    if _playwright_handle:
        await _playwright_handle.stop()


# ---------------------------------------------------------------------------
# JavaScript injected into the page to extract form fields
# ---------------------------------------------------------------------------

_SCAN_SCRIPT = """() => {
    const fields = [];
    const seen = new Set();

    // ---- label resolution (best-effort, covers most ATS implementations) ----
    function getLabel(el) {
        // aria-labelledby (highest priority, used heavily by Workday / Greenhouse)
        const lbBy = el.getAttribute('aria-labelledby');
        if (lbBy) {
            const txt = lbBy.split(' ')
                .map(id => document.getElementById(id))
                .filter(Boolean)
                .map(n => n.innerText.trim())
                .join(' ');
            if (txt) return txt;
        }
        // aria-label
        const ariaLbl = el.getAttribute('aria-label');
        if (ariaLbl) return ariaLbl.trim();
        // <label for="id">
        if (el.id) {
            const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
            if (lbl) return lbl.innerText.trim();
        }
        // wrapping <label> (strip the control's own text)
        const parentLabel = el.closest('label');
        if (parentLabel) {
            const clone = parentLabel.cloneNode(true);
            clone.querySelectorAll('input,select,textarea').forEach(e => e.remove());
            const txt = clone.innerText.trim();
            if (txt) return txt;
        }
        // immediately preceding sibling that looks like a label
        const prev = el.previousElementSibling;
        if (prev && ['LABEL','SPAN','DIV','P','DT','LI','H3','H4'].includes(prev.tagName)) {
            const txt = prev.innerText.trim();
            if (txt && txt.length < 120) return txt;
        }
        // placeholder / name / id as last resort
        return el.getAttribute('placeholder') || el.getAttribute('name') || el.getAttribute('id') || '';
    }

    // ---- stable CSS selector -----------------------------------------------
    function buildSelector(el) {
        if (el.id) return '#' + CSS.escape(el.id);
        const tag = el.tagName.toLowerCase();
        const nm = el.getAttribute('name');
        if (nm) return tag + '[name="' + CSS.escape(nm) + '"]';
        // positional fallback
        const siblings = Array.from(document.querySelectorAll(tag));
        return tag + ':nth-of-type(' + (siblings.indexOf(el) + 1) + ')';
    }

    // ---- per-element key for deduplication ---------------------------------
    function key(el) {
        return el.id || ('name:' + el.name) || buildSelector(el);
    }

    document.querySelectorAll('input, textarea, select').forEach(el => {
        const rawType = (el.getAttribute('type') || el.tagName).toLowerCase();

        // skip non-data controls
        if (['submit','button','reset','image','hidden'].includes(rawType)) return;

        // --- radio groups: collect as one entry per name --------------------
        if (rawType === 'radio') {
            const groupKey = 'radio::' + el.name;
            if (seen.has(groupKey)) return;
            seen.add(groupKey);

            const radios = document.querySelectorAll(
                'input[type="radio"][name="' + CSS.escape(el.name) + '"]'
            );
            const options = Array.from(radios).map(r => {
                // label for each individual radio button
                if (r.id) {
                    const lbl = document.querySelector('label[for="' + CSS.escape(r.id) + '"]');
                    if (lbl) return lbl.innerText.trim();
                }
                const p = r.closest('label');
                if (p) {
                    const c = p.cloneNode(true);
                    c.querySelectorAll('input').forEach(e => e.remove());
                    return c.innerText.trim();
                }
                return r.value;
            }).filter(Boolean);

            fields.push({
                label: getLabel(el),
                field_type: 'radio',
                name: el.name || el.id || '',
                selector: buildSelector(el),
                options,
                required: el.required || el.getAttribute('aria-required') === 'true',
                placeholder: '',
                current_value: (Array.from(radios).find(r => r.checked) || {}).value || '',
            });
            return;
        }

        // --- checkbox -------------------------------------------------------
        if (rawType === 'checkbox') {
            const cbKey = 'cb::' + (el.name || el.id);
            if (seen.has(cbKey)) return;
            seen.add(cbKey);
            fields.push({
                label: getLabel(el),
                field_type: 'checkbox',
                name: el.name || el.id || '',
                selector: buildSelector(el),
                options: [],
                required: el.required,
                placeholder: '',
                current_value: el.checked ? 'true' : 'false',
            });
            return;
        }

        // --- everything else (text, email, select, textarea, file…) ---------
        const k = key(el);
        if (seen.has(k)) return;
        seen.add(k);

        let options = [];
        if (el.tagName === 'SELECT') {
            options = Array.from(el.options)
                .map(o => o.text.trim())
                .filter(t => t && t !== '-- Select --' && t !== 'Select...');
        }

        const fieldType = el.tagName === 'SELECT' ? 'select'
            : el.tagName === 'TEXTAREA' ? 'textarea'
            : ['text','email','tel','number','url','password','date','file'].includes(rawType)
                ? rawType : 'other';

        fields.push({
            label: getLabel(el),
            field_type: fieldType,
            name: el.name || el.id || '',
            selector: buildSelector(el),
            options,
            required: el.required || el.getAttribute('aria-required') === 'true',
            placeholder: el.getAttribute('placeholder') || '',
            current_value: el.value || '',
        });
    });

    return fields;
}"""


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

async def scan_fields(page: Page) -> list[FormField]:
    """Extract all interactive form fields from the current page DOM."""
    raw: list[dict] = await page.evaluate(_SCAN_SCRIPT)
    return [
        FormField(
            label=r["label"],
            field_type=r["field_type"],
            name=r["name"],
            selector=r["selector"],
            options=r.get("options", []),
            required=r.get("required", False),
            placeholder=r.get("placeholder", ""),
            current_value=r.get("current_value", ""),
        )
        for r in raw
    ]


async def open_and_scan(url: str, context: BrowserContext) -> tuple[Page, list[FormField]]:
    """Open the URL in a new tab and return (page, fields)."""
    page = await context.new_page()
    await page.goto(url, wait_until="networkidle", timeout=60_000)
    # Some SPAs need a beat after networkidle before the form renders
    await page.wait_for_timeout(1_500)
    fields = await scan_fields(page)
    return page, fields


# ---------------------------------------------------------------------------
# Filling
# ---------------------------------------------------------------------------

async def fill_fields(page: Page, instructions: list[FillInstruction]) -> None:
    """Apply fill instructions to the live page. Errors are logged, not raised,
    so one bad field doesn't abort the rest."""
    for instr in instructions:
        if not instr.value:
            continue
        try:
            await _fill_one(page, instr.field, instr.value)
        except Exception as exc:
            label = instr.field.label or instr.field.selector
            print(f"[browser] could not fill '{label}': {exc}")


async def _fill_one(page: Page, f: FormField, value: str) -> None:
    """Fill a single field. Dispatches on field_type."""
    if f.field_type == "file":
        p = Path(value)
        if p.exists():
            await page.locator(f.selector).first.set_input_files(str(p))
        else:
            print(f"[browser] resume file not found at {value!r}, skipping upload")
        return

    if f.field_type == "select":
        loc = page.locator(f.selector).first
        # Try matching by visible label first, then raw value attribute
        try:
            await loc.select_option(label=value, timeout=4_000)
        except Exception:
            try:
                await loc.select_option(value=value, timeout=4_000)
            except Exception:
                # Partial-text match on visible options
                for opt in f.options:
                    if value.lower() in opt.lower():
                        await loc.select_option(label=opt, timeout=4_000)
                        return
                raise
        return

    if f.field_type == "radio":
        name_attr = f.name
        if name_attr:
            radios = page.locator(f'input[type="radio"][name="{name_attr}"]')
        else:
            # Fallback: radios near the first-detected selector
            radios = page.locator(f.selector)

        count = await radios.count()
        for i in range(count):
            radio = radios.nth(i)
            label_text = await _radio_label(page, radio)
            if value.lower() in label_text.lower() or label_text.lower() in value.lower():
                await radio.check()
                return

        # Last resort: match by value attribute
        try:
            fallback = page.locator(f'input[type="radio"][name="{name_attr}"][value="{value}"]')
            await fallback.first.check(timeout=3_000)
        except Exception:
            print(f"[browser] could not match radio option '{value}' for '{f.label}'")
        return

    if f.field_type == "checkbox":
        loc = page.locator(f.selector).first
        should_check = value.strip().lower() in ("yes", "true", "1", "checked", "on")
        if should_check:
            await loc.check()
        else:
            await loc.uncheck()
        return

    # text / email / tel / number / textarea / date / url / password / other
    loc = page.locator(f.selector).first
    await loc.click()
    await loc.fill(value)


async def _radio_label(page: Page, radio_loc) -> str:
    """Return the visible label text for a single radio element."""
    return await radio_loc.evaluate("""el => {
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
        if (el.id) {
            const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
            if (lbl) return lbl.innerText.trim();
        }
        const parent = el.closest('label');
        if (parent) {
            const c = parent.cloneNode(true);
            c.querySelectorAll('input').forEach(e => e.remove());
            return c.innerText.trim();
        }
        return el.value || '';
    }""")


# ---------------------------------------------------------------------------
# Screenshot
# ---------------------------------------------------------------------------

async def take_screenshot(page: Page, out_path: Path | None = None) -> bytes:
    """Full-page screenshot; saves to out_path if given, always returns PNG bytes."""
    data = await page.screenshot(full_page=True)
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
    return data


# ---------------------------------------------------------------------------
# Submit — only reachable after explicit human approval
# ---------------------------------------------------------------------------

async def submit_form(page: Page) -> None:
    """Click the submit button.

    IMPORTANT: this function is intentionally only called from the
    apply_and_submit node, which is only reachable after the review gate
    returns an 'approve' decision.
    """
    candidates = [
        'button[type="submit"]',
        'input[type="submit"]',
        'button:has-text("Submit Application")',
        'button:has-text("Submit")',
        'button:has-text("Apply Now")',
        'button:has-text("Apply")',
        'button:has-text("Send Application")',
        'button:has-text("Send")',
        'button:has-text("Confirm")',
    ]
    for sel in candidates:
        locator = page.locator(sel).first
        if await locator.count() > 0:
            await locator.click()
            # Wait for navigation or network idle after submit
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass  # Some forms use SPAs that never fully 'idle'
            return

    raise RuntimeError(
        "No submit button found. Please submit the form manually in the browser window."
    )


# ---------------------------------------------------------------------------
# Multi-step form support
# ---------------------------------------------------------------------------

async def click_next_and_rescan(page: Page) -> list[FormField]:
    """Click Next/Continue and re-scan the new step's fields.

    Call this from the graph when the form has multiple pages (e.g. Workday,
    Lever, some Greenhouse flows). Returns the fields for the new step.
    """
    next_selectors = [
        'button:has-text("Next")',
        'button:has-text("Continue")',
        'button:has-text("Next Step")',
        'button[aria-label*="next" i]',
        'a:has-text("Next")',
    ]
    for sel in next_selectors:
        locator = page.locator(sel).first
        if await locator.count() > 0:
            await locator.click()
            try:
                await page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            await page.wait_for_timeout(1_000)
            return await scan_fields(page)

    raise RuntimeError(
        "No 'Next'/'Continue' button found. The form may already be on its last step."
    )


# ---------------------------------------------------------------------------
# Quick smoke-test (python -m src.browser <url>)
# ---------------------------------------------------------------------------

async def _smoke_test(url: str) -> None:
    browser, context = await launch_browser(headless=False)
    try:
        page, fields = await open_and_scan(url, context)
        print(f"\nDetected {len(fields)} field(s) on {url}\n")
        for f in fields:
            opts = f"  options={f.options[:3]}" if f.options else ""
            req = " [required]" if f.required else ""
            print(f"  [{f.field_type:10s}] {f.label!r:40s}  name={f.name!r}{req}{opts}")
        input("\nPress Enter to close browser…")
    finally:
        await close_browser()


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python -m src.browser <url>")
        sys.exit(1)
    asyncio.run(_smoke_test(sys.argv[1]))
