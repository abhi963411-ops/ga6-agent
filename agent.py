import asyncio
import base64
import html
import json
import os
import re
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin

import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI
from playwright.async_api import BrowserContext, Locator, Page, async_playwright

load_dotenv()

GA6_URL = os.getenv("GA6_URL", "https://exam.sanand.workers.dev/tds-2026-09-ga6")
POLL_INTERVAL_SEC = int(os.getenv("POLL_INTERVAL_SEC", "20"))
PAGE_RELOAD_INTERVAL_SEC = int(os.getenv("PAGE_RELOAD_INTERVAL_SEC", "600"))
RECYCLE_BROWSER_HOURS = float(os.getenv("RECYCLE_BROWSER_HOURS", "4"))
MAX_AGENT_TURNS = int(os.getenv("MAX_AGENT_TURNS", "14"))
HEADLESS = os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")
BROWSER_CHANNEL = os.getenv("BROWSER_CHANNEL", "").strip() or None
PORT = int(os.getenv("PORT", "8080"))

SKIP_QUESTIONS = {
    q.strip()
    for q in os.getenv("SKIP_QUESTIONS", "q-funny-singing-review-server").split(",")
    if q.strip()
}

PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "./browser_profile")).resolve()
WORKSPACE_DIR = Path(os.getenv("WORKSPACE_DIR", "./workspace")).resolve()
WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
PROFILE_DIR.mkdir(parents=True, exist_ok=True)

USER_FILE = WORKSPACE_DIR / "user.json"
STATE_FILE = WORKSPACE_DIR / "state.json"

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_USERNAME = os.getenv("GITHUB_USERNAME", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "ga6-agent").strip()
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main").strip()

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv(
    "LLM_BASE_URL",
    "https://generativelanguage.googleapis.com/v1beta/openai/",
).strip()
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.5-flash-lite").strip()
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "medium").strip()

DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN", "").strip() or secrets.token_urlsafe(12)

client = AsyncOpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL)

recent_logs: list[str] = []
runtime_status: dict[str, Any] = {
    "started_at": datetime.now(timezone.utc).isoformat(),
    "logged_in": False,
    "user_email": None,
    "monitor_state": "starting",
    "last_poll": None,
    "questions": {},
}
auth_updated_event = asyncio.Event()


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    recent_logs.append(line)
    if len(recent_logs) > 200:
        recent_logs.pop(0)
    try:
        with (WORKSPACE_DIR / "agent.log").open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("solved", {})
                data.setdefault("attempts", {})
                return data
        except Exception:
            pass
    return {"solved": {}, "attempts": {}}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def parse_user_json(raw: str) -> dict[str, Any] | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, str):
            data = json.loads(data)
        if isinstance(data, dict) and data.get("email") and data.get("quizSign"):
            return data
    except Exception:
        return None
    return None


def load_saved_user() -> dict[str, Any] | None:
    env_raw = os.getenv("EXAM_USER_JSON", "")
    if env_raw:
        parsed = parse_user_json(env_raw)
        if parsed:
            return parsed
    if USER_FILE.exists():
        parsed = parse_user_json(USER_FILE.read_text(encoding="utf-8"))
        if parsed:
            return parsed
    return None


def save_user_data(data: dict[str, Any]) -> None:
    USER_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "none"
    local, dom = email.split("@", 1)
    if len(local) <= 2:
        return f"**@{dom}"
    return f"{local[:2]}***@{dom}"


# -------------------------
# Network & Page Capturing
# -------------------------


def attach_network_logger(page: Page, bucket: list[dict[str, Any]]) -> None:
    async def on_response(response) -> None:
        try:
            ct = response.headers.get("content-type", "").lower()
            url = response.url
            if any(
                k in ct for k in ("json", "csv", "svg", "text/plain", "xml", "javascript")
            ) and ("workers.dev" in url or "/questionData" in url or "data" in url.lower()):
                body = await response.text()
                bucket.append(
                    {
                        "time": datetime.now(timezone.utc).isoformat(),
                        "url": url,
                        "status": response.status,
                        "content_type": ct,
                        "body": body[:25000],
                    }
                )
                if len(bucket) > 50:
                    bucket.pop(0)
        except Exception:
            pass

    page.on("response", lambda r: asyncio.create_task(on_response(r)))


async def capture_visual_assets(scope: Page | Locator, prefix: str) -> list[Path]:
    """Capture screenshot plus any canvas, svg, and img elements inside scope."""
    image_paths: list[Path] = []

    shot_path = WORKSPACE_DIR / f"{prefix}_screenshot.png"
    if isinstance(scope, Page):
        await scope.screenshot(path=str(shot_path), full_page=True)
    else:
        await scope.screenshot(path=str(shot_path))
    image_paths.append(shot_path)

    canvases = scope.locator("canvas")
    for i in range(min(await canvases.count(), 3)):
        try:
            box = await canvases.nth(i).bounding_box()
            if box and box["width"] > 40 and box["height"] > 40:
                data_url = await canvases.nth(i).evaluate("el => el.toDataURL('image/png')")
                if data_url and "," in data_url:
                    p = WORKSPACE_DIR / f"{prefix}_canvas_{i}.png"
                    p.write_bytes(base64.b64decode(data_url.split(",", 1)[1]))
                    image_paths.append(p)
        except Exception:
            pass

    for tag in ("svg", "img"):
        els = scope.locator(tag)
        for i in range(min(await els.count(), 3)):
            try:
                box = await els.nth(i).bounding_box()
                if box and box["width"] > 80 and box["height"] > 80:
                    p = WORKSPACE_DIR / f"{prefix}_{tag}_{i}.png"
                    await els.nth(i).screenshot(path=str(p))
                    image_paths.append(p)
            except Exception:
                pass

    return image_paths


async def discover_task_links(card: Locator, base_url: str) -> list[str]:
    """Find actionable links inside a question card (e.g. Open your chart / questionData)."""
    hrefs = await card.evaluate(
        """el => Array.from(el.querySelectorAll('.card-body a[href]'))
            .map(a => a.getAttribute('href') || '')
            .filter(Boolean)"""
    )
    urls: list[str] = []
    for href in hrefs:
        if href.startswith("#") or href.endswith("#askai"):
            continue
        if "github.com/sanand0/tools-in-data-science-public/discussions" in href:
            continue
        if href.rstrip("/") == "/score":
            continue
        abs_url = urljoin(base_url, href)
        if abs_url not in urls:
            urls.append(abs_url)
    return urls


async def capture_task_page(task_page: Page, task_logs: list[dict[str, Any]]) -> dict[str, Any]:
    """Capture DOM, visible text, network logs, and visual assets of the opened task/chart page."""
    await asyncio.sleep(2)
    try:
        body_text = await task_page.locator("body").inner_text()
    except Exception:
        body_text = ""
    try:
        body_html = await task_page.evaluate("() => document.documentElement.outerHTML")
    except Exception:
        body_html = ""

    (WORKSPACE_DIR / "task_text.txt").write_text(body_text, encoding="utf-8")
    (WORKSPACE_DIR / "task_dom.html").write_text(body_html, encoding="utf-8")
    (WORKSPACE_DIR / "task_network_log.json").write_text(
        json.dumps(task_logs[-30:], indent=2), encoding="utf-8"
    )
    image_paths = await capture_visual_assets(task_page, "task")
    return {
        "url": task_page.url,
        "text": body_text,
        "image_paths": [str(p) for p in image_paths],
    }


async def capture_question_context(
    context: BrowserContext,
    main_page: Page,
    card: Locator,
    qid: str,
    main_logs: list[dict[str, Any]],
) -> tuple[dict[str, Any], Page | None, list[dict[str, Any]]]:
    """Capture main question card + open any task link (like /questionData) in a second tab."""
    await card.scroll_into_view_if_needed()
    await asyncio.sleep(0.8)

    q_text = await card.inner_text()
    q_html = await card.inner_html()

    (WORKSPACE_DIR / "q_text.txt").write_text(q_text, encoding="utf-8")
    (WORKSPACE_DIR / "q_dom.html").write_text(q_html, encoding="utf-8")
    (WORKSPACE_DIR / "main_network_log.json").write_text(
        json.dumps(main_logs[-30:], indent=2), encoding="utf-8"
    )
    main_images = await capture_visual_assets(card, "q")

    task_links = await discover_task_links(card, main_page.url)
    task_page: Page | None = None
    task_logs: list[dict[str, Any]] = []
    task_ctx: dict[str, Any] | None = None

    # Prefer /questionData link if present, otherwise first actionable task link
    target_url = next((u for u in task_links if "/questionData" in u), None)
    if not target_url and task_links:
        target_url = task_links[0]

    if target_url:
        log(f"[{qid}] Opening task link: {target_url.split('?')[0]}?...")
        task_page = await context.new_page()
        attach_network_logger(task_page, task_logs)
        try:
            await task_page.goto(target_url, wait_until="networkidle", timeout=45000)
        except Exception as e:
            log(f"[{qid}] task_page goto warning: {e}")
        task_ctx = await capture_task_page(task_page, task_logs)

    all_images = []
    if task_ctx:
        all_images.extend(task_ctx["image_paths"])
    all_images.extend(str(p) for p in main_images)

    return (
        {
            "qid": qid,
            "q_text": q_text,
            "task_links": task_links,
            "task_ctx": task_ctx,
            "image_paths": all_images,
        },
        task_page,
        task_logs,
    )


# -------------------------
# Agent Tools
# -------------------------


async def tool_run_python(code: str) -> str:
    """Run Python code inside ./workspace and return stdout/stderr."""
    script_path = WORKSPACE_DIR / "_agent_script.py"
    script_path.write_text(code, encoding="utf-8")
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script_path),
            cwd=str(WORKSPACE_DIR),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        out = stdout.decode(errors="replace")
        err = stderr.decode(errors="replace")
        return f"EXIT CODE: {proc.returncode}\nSTDOUT:\n{out}\nSTDERR:\n{err}"[:8000]
    except asyncio.TimeoutError:
        return "ERROR: Python execution timed out after 60s."


def _contains_sensitive_data(files: dict[str, str], user_data: dict[str, Any] | None) -> str | None:
    """Ensure student email, quizSign, tokens, or sign-in links are never published."""
    forbidden: list[tuple[str, str]] = []
    if GITHUB_TOKEN:
        forbidden.append(("GITHUB_TOKEN", GITHUB_TOKEN))
    if LLM_API_KEY:
        forbidden.append(("LLM_API_KEY", LLM_API_KEY))
    if user_data:
        if user_data.get("email"):
            forbidden.append(("student_email", str(user_data["email"])))
        if user_data.get("quizSign"):
            forbidden.append(("quizSign", str(user_data["quizSign"])))

    for fname, content in files.items():
        for label, secret_val in forbidden:
            if secret_val and secret_val in content:
                return f"Refusing to publish {fname}: contains forbidden {label}."
        if re.search(r"(quizSign=|id_token=)", content):
            return f"Refusing to publish {fname}: contains sign-in/query token link."
    return None


async def tool_github_publish(
    files: dict[str, str],
    commit_message: str = "Automated GA6 submission",
    branch: str = GITHUB_BRANCH,
) -> str:
    """Publish multiple files in a SINGLE atomic commit and return commit SHA + permalinks."""
    if not GITHUB_TOKEN or not GITHUB_USERNAME:
        return "ERROR: GITHUB_TOKEN or GITHUB_USERNAME not set in environment."
    if not files:
        return "ERROR: files dictionary cannot be empty."

    user_data = load_saved_user()
    leak_err = _contains_sensitive_data(files, user_data)
    if leak_err:
        return f"ERROR: {leak_err}"

    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    repo_api = f"https://api.github.com/repos/{GITHUB_USERNAME}/{GITHUB_REPO}"

    async with httpx.AsyncClient(headers=headers, timeout=30) as http:
        r = await http.get(repo_api)
        if r.status_code == 404:
            cr = await http.post(
                "https://api.github.com/user/repos",
                json={"name": GITHUB_REPO, "private": False, "auto_init": True},
            )
            if cr.status_code not in (200, 201):
                return f"ERROR creating repo: {cr.status_code} {cr.text}"
            await asyncio.sleep(2)

        # Ensure branch ref exists; if repo is completely empty, bootstrap README.md first
        ref_r = await http.get(f"{repo_api}/git/ref/heads/{branch}")
        if ref_r.status_code in (404, 409):
            init_payload = {
                "message": "Initialize repository",
                "content": base64.b64encode(b"# GA6 Submissions\n").decode("ascii"),
            }
            init_r = await http.put(f"{repo_api}/contents/README.md", json=init_payload)
            if init_r.status_code not in (200, 201):
                return f"ERROR initializing empty repo: {init_r.status_code} {init_r.text}"
            await asyncio.sleep(1)
            ref_r = await http.get(f"{repo_api}/git/ref/heads/{branch}")

        if ref_r.status_code != 200:
            return f"ERROR getting branch ref heads/{branch}: {ref_r.status_code} {ref_r.text}"

        head_commit_sha = ref_r.json()["object"]["sha"]
        commit_r = await http.get(f"{repo_api}/git/commits/{head_commit_sha}")
        if commit_r.status_code != 200:
            return f"ERROR getting head commit: {commit_r.status_code} {commit_r.text}"
        base_tree_sha = commit_r.json()["tree"]["sha"]

        tree_entries = []
        clean_paths = []
        for filepath, content in files.items():
            clean_path = filepath.lstrip("/")
            clean_paths.append(clean_path)
            blob_r = await http.post(
                f"{repo_api}/git/blobs",
                json={"content": content, "encoding": "utf-8"},
            )
            if blob_r.status_code not in (200, 201):
                return f"ERROR creating blob for {clean_path}: {blob_r.status_code} {blob_r.text}"
            tree_entries.append(
                {
                    "path": clean_path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob_r.json()["sha"],
                }
            )

        tree_r = await http.post(
            f"{repo_api}/git/trees",
            json={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        if tree_r.status_code not in (200, 201):
            return f"ERROR creating tree: {tree_r.status_code} {tree_r.text}"
        new_tree_sha = tree_r.json()["sha"]

        new_commit_r = await http.post(
            f"{repo_api}/git/commits",
            json={
                "message": commit_message,
                "tree": new_tree_sha,
                "parents": [head_commit_sha],
            },
        )
        if new_commit_r.status_code not in (200, 201):
            return f"ERROR creating commit: {new_commit_r.status_code} {new_commit_r.text}"
        new_commit_sha = new_commit_r.json()["sha"]

        patch_r = await http.patch(
            f"{repo_api}/git/refs/heads/{branch}",
            json={"sha": new_commit_sha, "force": False},
        )
        if patch_r.status_code != 200:
            return f"ERROR updating ref heads/{branch}: {patch_r.status_code} {patch_r.text}"

        permalinks = {
            p: f"https://github.com/{GITHUB_USERNAME}/{GITHUB_REPO}/blob/{new_commit_sha}/{p}"
            for p in clean_paths
        }
        raw_permalinks = {
            p: f"https://raw.githubusercontent.com/{GITHUB_USERNAME}/{GITHUB_REPO}/{new_commit_sha}/{p}"
            for p in clean_paths
        }
        return json.dumps(
            {
                "commit_sha": new_commit_sha,
                "commit_url": f"https://github.com/{GITHUB_USERNAME}/{GITHUB_REPO}/commit/{new_commit_sha}",
                "permalinks": permalinks,
                "raw_permalinks": raw_permalinks,
            },
            indent=2,
        )


async def tool_inspect_page_js(
    main_page: Page, task_page: Page | None, js_code: str, target: str = "task"
) -> str:
    """Execute JS on the task/chart page or main GA6 page."""
    pg = task_page if (target == "task" and task_page is not None) else main_page
    try:
        res = await pg.evaluate(js_code)
        return json.dumps(res, default=str)[:8000]
    except Exception as e:
        return f"JS ERROR: {e}"


async def tool_interact_task_page(
    task_page: Page | None,
    action: str,
    x: float | None = None,
    y: float | None = None,
    x_end: float | None = None,
    steps: int = 25,
    selector: str | None = None,
    wait_ms: int = 300,
) -> str:
    """Interact with the opened task/chart page (move, click, hover_selector, sweep_x, screenshot)."""
    if task_page is None:
        return "ERROR: No task page is currently open."

    try:
        if action == "screenshot":
            p = WORKSPACE_DIR / "task_latest.png"
            await task_page.screenshot(path=str(p), full_page=True)
            txt = await task_page.locator("body").inner_text()
            return f"Saved task_latest.png.\nBODY TEXT:\n{txt[:4000]}"

        if action == "move" and x is not None and y is not None:
            await task_page.mouse.move(x, y)
            await asyncio.sleep(wait_ms / 1000)
            txt = await task_page.locator("body").inner_text()
            return f"Moved to ({x}, {y}).\nBODY TEXT:\n{txt[:4000]}"

        if action == "click":
            if selector:
                await task_page.locator(selector).first.click()
            elif x is not None and y is not None:
                await task_page.mouse.click(x, y)
            else:
                return "ERROR: click requires selector or (x, y)."
            await asyncio.sleep(wait_ms / 1000)
            txt = await task_page.locator("body").inner_text()
            return f"Clicked.\nBODY TEXT:\n{txt[:4000]}"

        if action == "hover_selector" and selector:
            await task_page.locator(selector).first.hover()
            await asyncio.sleep(wait_ms / 1000)
            txt = await task_page.locator("body").inner_text()
            return f"Hovered {selector}.\nBODY TEXT:\n{txt[:4000]}"

        if action == "sweep_x" and x is not None and y is not None and x_end is not None:
            n = max(2, min(int(steps), 100))
            samples = []
            for i in range(n):
                cx = x + (x_end - x) * i / (n - 1)
                await task_page.mouse.move(cx, y)
                await asyncio.sleep(max(50, wait_ms) / 1000)
                txt = await task_page.locator("body").inner_text()
                samples.append({"x": round(cx, 1), "y": y, "text": txt[:600]})
            (WORKSPACE_DIR / "sweep_samples.json").write_text(
                json.dumps(samples, indent=2), encoding="utf-8"
            )
            return f"Swept {n} points from x={x} to x={x_end} at y={y}. Saved to sweep_samples.json. First 3: {json.dumps(samples[:3])}"

        return f"ERROR: Unsupported action or missing params: {action}"
    except Exception as e:
        return f"INTERACT ERROR: {e}"


async def tool_open_url_in_task_page(
    context: BrowserContext,
    existing_task_page: Page | None,
    task_logs: list[dict[str, Any]],
    url: str,
) -> tuple[str, Page]:
    pg = existing_task_page or await context.new_page()
    if existing_task_page is None:
        attach_network_logger(pg, task_logs)
    await pg.goto(url, wait_until="networkidle", timeout=45000)
    ctx = await capture_task_page(pg, task_logs)
    return (
        f"Opened {pg.url}. Captured {[Path(p).name for p in ctx['image_paths']]}, task_text.txt, task_dom.html, task_network_log.json.\nTEXT:\n{ctx['text'][:4000]}",
        pg,
    )


async def tool_submit_question_answer(
    main_page: Page,
    qid: str,
    answer_text: str | None = None,
    inputs: dict[str, str] | None = None,
    submit_button_text: str | None = None,
    also_check: bool = True,
    also_save: bool = True,
) -> str:
    """Fill input(s) in a question card, click its submit/check button, and optionally click Save."""
    card = main_page.locator(f"details[data-question='{qid}']").first
    if await card.count() == 0:
        return f"ERROR: Question card '{qid}' not found on page."

    if inputs:
        for selector, val in inputs.items():
            el = card.locator(selector).first
            if await el.count() == 0:
                return f"ERROR: Input '{selector}' not found inside '{qid}'."
            await el.fill(str(val))
    elif answer_text is not None:
        input_el = card.locator(
            "input:not([type='hidden']):not([type='button']):not([type='submit']), textarea, select"
        ).first
        if await input_el.count() == 0:
            return f"ERROR: No visible input/textarea/select found inside '{qid}'."
        tag = await input_el.evaluate("e => e.tagName.toLowerCase()")
        if tag == "select":
            await input_el.select_option(str(answer_text))
        else:
            await input_el.fill(str(answer_text))

    await asyncio.sleep(0.4)

    btn_clicked = None
    if submit_button_text:
        btn = card.locator(f"button:has-text('{submit_button_text}')").first
        if await btn.count() == 0:
            return f"ERROR: Button '{submit_button_text}' not found in '{qid}'."
        await btn.click()
        btn_clicked = submit_button_text
        await asyncio.sleep(5)
    else:
        submit_grade = card.locator("button:has-text('Submit and grade')").first
        if await submit_grade.count() > 0 and await submit_grade.is_visible():
            await submit_grade.click()
            btn_clicked = "Submit and grade"
            await asyncio.sleep(5)

    if also_check:
        check_btn = card.locator("button.check-answer, button:has-text('Check')").first
        if await check_btn.count() > 0 and await check_btn.is_enabled():
            await check_btn.click()
            btn_clicked = btn_clicked or "Check"
            await asyncio.sleep(3)

    if also_save:
        save_btn = main_page.locator("button.save-action:has-text('Save')").first
        if await save_btn.count() > 0 and await save_btn.is_visible() and await save_btn.is_enabled():
            await save_btn.click()
            await asyncio.sleep(3)

    card_text = await card.inner_text()
    card_classes = await card.get_attribute("class") or ""
    await card.screenshot(path=str(WORKSPACE_DIR / f"{qid}_after_submit.png"))

    submission_status = ""
    sub_el = main_page.locator("#submission-status")
    if await sub_el.count() > 0:
        submission_status = await sub_el.inner_text()

    return (
        f"BUTTONS CLICKED: {btn_clicked} (also_check={also_check}, also_save={also_save})\n"
        f"CARD CLASSES: {card_classes}\n"
        f"CARD TEXT:\n{card_text}\n\n"
        f"EXAM SUBMISSION STATUS:\n{submission_status}"
    )


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Run Python code in ./workspace (contains task_text.txt, task_dom.html, "
                "task_network_log.json, task_screenshot.png, task_canvas_*.png, q_text.txt, "
                "q_dom.html, q_screenshot.png). Use this to inspect DOM/SVG/network payloads "
                "or analyze chart images with PIL/numpy/pandas."
            ),
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_page_js",
            "description": "Evaluate JavaScript in the browser page context ('task' for the opened chart/task page, 'main' for the GA6 page).",
            "parameters": {
                "type": "object",
                "properties": {
                    "js_code": {"type": "string"},
                    "target": {"type": "string", "enum": ["task", "main"]},
                },
                "required": ["js_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "interact_task_page",
            "description": "Interact with the opened task/chart page via mouse/clicks/hover/sweep_x/screenshot to trigger tooltips or inspect dynamic charts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["screenshot", "move", "click", "hover_selector", "sweep_x"],
                    },
                    "x": {"type": "number"},
                    "y": {"type": "number"},
                    "x_end": {"type": "number"},
                    "steps": {"type": "integer"},
                    "selector": {"type": "string"},
                    "wait_ms": {"type": "integer"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url_in_task_page",
            "description": "Navigate the task browser tab to a specific URL and capture its DOM, network logs, and screenshots.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "github_publish",
            "description": (
                "Commit all provided UTF-8 files together in ONE atomic commit on the public GitHub repo "
                "and return commit_sha and commit permalinks (e.g. https://github.com/user/repo/blob/<sha>/report.json). "
                "NEVER include sign-in links, tokens, or student emails."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "commit_message": {"type": "string"},
                },
                "required": ["files"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_question_answer",
            "description": (
                "Fill the answer input(s) inside the question card on GA6, click Submit and grade / Check, "
                "and click Save, then return full grader feedback."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "answer_text": {"type": "string"},
                    "inputs": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "submit_button_text": {"type": "string"},
                    "also_check": {"type": "boolean"},
                    "also_save": {"type": "boolean"},
                },
            },
        },
    },
]


# -------------------------
# Autonomous Solver
# -------------------------


def _is_question_solved_from_feedback(qid: str, feedback: str) -> bool:
    if qid == "q-night-chart-server":
        m = re.search(r"(\d+)/(\d+)\s+exact values", feedback)
        if m:
            return int(m.group(2)) > 0 and m.group(1) == m.group(2)
        return "Best score: 1" in feedback or "Best mark: 1" in feedback
    return (
        "CARD CLASSES: " in feedback
        and "solved" in feedback.split("CARD CLASSES: ", 1)[1].splitlines()[0].split()
    ) or "Saved: 1" in feedback or "Correct!" in feedback


async def chat_completion_with_retry(**kwargs):
    """Call OpenAI-compatible LLM endpoint with exponential backoff on 503/429 errors."""
    last_err: Exception | None = None
    for attempt in range(6):
        try:
            return await client.chat.completions.create(**kwargs)
        except Exception as e:
            last_err = e
            err_txt = str(e).upper()
            if any(k in err_txt for k in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "500")):
                delay = min(30, 2 ** (attempt + 1))
                log(
                    f"LLM transient error (attempt {attempt + 1}/6), "
                    f"retrying in {delay}s: {str(e)[:120]}"
                )
                await asyncio.sleep(delay)
                continue
            raise
    raise last_err  # type: ignore[misc]


async def solve_question(
    context: BrowserContext,
    main_page: Page,
    card: Locator,
    qid: str,
    main_logs: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Capture question + any linked task page and run the LLM agent loop to solve it."""
    log(f"[{qid}] Solving question using {LLM_MODEL}...")
    ctx, task_page, task_logs = await capture_question_context(
        context, main_page, card, qid, main_logs
    )

    try:
        system_prompt = (
            "You are an autonomous AI agent solving a question on the IIT Madras TDS GA6 exam page.\n"
            "Read EVERY instruction in the question and opened task page carefully.\n"
            "Guidelines:\n"
            "1. First inspect workspace files (`task_network_log.json`, `task_dom.html`, `task_text.txt`, `q_dom.html`, `q_text.txt`) "
            "using `run_python` or `inspect_page_js`. Exact data is often in network JSON, SVG attributes, inline JS variables, or canvas/chart state.\n"
            "2. If the task is an interactive chart without raw data in DOM/network, use `interact_task_page` (e.g. `move`, `sweep_x`) "
            "or `run_python` with PIL/numpy on `task_canvas_*.png` / `task_screenshot.png` to extract exact values.\n"
            "3. If GitHub publishing is required (such as Q2 'The chart without a CSV'):\n"
            "   - Publish `report.json`, `README.md`, and `extract.txt` TOGETHER in ONE `github_publish` call so they are in the exact same commit.\n"
            "   - NEVER include sign-in links, tokens (`quizSign`, API keys), or student emails in any published file.\n"
            "   - Submit the exact **commit permalink** (`permalinks['report.json']`, i.e. `/blob/<commit_sha>/report.json`), NEVER a branch URL.\n"
            "4. Call `submit_question_answer` to submit, grade, and save. If feedback shows errors or partial score, fix and retry."
        )

        task_summary = (
            f"Opened task URL: {ctx['task_ctx']['url']}\n--- TASK PAGE TEXT ---\n{ctx['task_ctx']['text'][:6000]}"
            if ctx["task_ctx"]
            else "No separate task page link was opened."
        )

        user_content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Question ID: {qid}\n"
                    f"Workspace image files: {[Path(p).name for p in ctx['image_paths']]}\n"
                    f"Workspace text/data files: q_text.txt, q_dom.html, main_network_log.json"
                    + (", task_text.txt, task_dom.html, task_network_log.json" if ctx["task_ctx"] else "")
                    + f"\n\n--- QUESTION CARD TEXT ---\n{ctx['q_text']}\n\n{task_summary}"
                ),
            }
        ]

        for img_path in ctx["image_paths"][:4]:
            b64 = base64.b64encode(Path(img_path).read_bytes()).decode("ascii")
            user_content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        solved = False
        last_feedback = ""

        for turn in range(1, MAX_AGENT_TURNS + 1):
            log(f"[{qid}] Agent turn {turn}/{MAX_AGENT_TURNS}...")
            resp = await chat_completion_with_retry(
                model=LLM_MODEL,
                reasoning_effort=LLM_REASONING_EFFORT,
                messages=messages,
                tools=TOOLS_SCHEMA,
                tool_choice="auto",
            )
            msg = resp.choices[0].message
            messages.append(msg.model_dump(exclude_none=True))

            if msg.content:
                log(f"[{qid}] Thought: {msg.content[:300]}")

            if not msg.tool_calls:
                break

            for tc in msg.tool_calls:
                name = tc.function.name
                args = json.loads(tc.function.arguments or "{}")
                log(f"[{qid}] Tool: {name}({list(args.keys())})")

                if name == "run_python":
                    result = await tool_run_python(args["code"])
                elif name == "inspect_page_js":
                    result = await tool_inspect_page_js(
                        main_page, task_page, args["js_code"], args.get("target", "task")
                    )
                elif name == "interact_task_page":
                    result = await tool_interact_task_page(
                        task_page,
                        action=args["action"],
                        x=args.get("x"),
                        y=args.get("y"),
                        x_end=args.get("x_end"),
                        steps=args.get("steps", 25),
                        selector=args.get("selector"),
                        wait_ms=args.get("wait_ms", 300),
                    )
                elif name == "open_url_in_task_page":
                    result, task_page = await tool_open_url_in_task_page(
                        context, task_page, task_logs, args["url"]
                    )
                elif name == "github_publish":
                    result = await tool_github_publish(
                        files=args["files"],
                        commit_message=args.get("commit_message", f"GA6 {qid} submission"),
                    )
                elif name == "submit_question_answer":
                    result = await tool_submit_question_answer(
                        main_page,
                        qid,
                        answer_text=args.get("answer_text"),
                        inputs=args.get("inputs"),
                        submit_button_text=args.get("submit_button_text"),
                        also_check=args.get("also_check", True),
                        also_save=args.get("also_save", True),
                    )
                    last_feedback = result
                else:
                    result = f"Unknown tool: {name}"

                log(f"[{qid}] Result: {result[:220]}")
                messages.append(
                    {"role": "tool", "tool_call_id": tc.id, "content": result}
                )

                if name == "submit_question_answer" and _is_question_solved_from_feedback(qid, result):
                    log(f"[{qid}] SUCCESS! Full score achieved and saved.")
                    solved = True
                    break

            if solved:
                break

        (WORKSPACE_DIR / f"transcript_{qid}.json").write_text(
            json.dumps(messages, indent=2, default=str), encoding="utf-8"
        )
        return solved, last_feedback
    finally:
        if task_page is not None:
            try:
                await task_page.close()
            except Exception:
                pass


# -------------------------
# Built-in Web Dashboard
# -------------------------


def _http_response(status: int, content_type: str, body: str) -> bytes:
    reason = {200: "OK", 401: "Unauthorized", 404: "Not Found", 400: "Bad Request"}.get(
        status, "OK"
    )
    encoded = body.encode("utf-8")
    headers = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {content_type}; charset=utf-8\r\n"
        f"Content-Length: {len(encoded)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    return headers + encoded


async def handle_http_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        raw = await asyncio.wait_for(reader.read(65536), timeout=5)
        if not raw:
            return
        head_sep = raw.find(b"\r\n\r\n")
        head_bytes = raw[:head_sep] if head_sep != -1 else raw
        body_bytes = raw[head_sep + 4 :] if head_sep != -1 else b""

        lines = head_bytes.decode("utf-8", errors="replace").split("\r\n")
        req_line = lines[0].split(" ")
        if len(req_line) < 2:
            return
        method, path = req_line[0].upper(), req_line[1]

        headers: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        content_len = int(headers.get("content-length", "0") or "0")
        while len(body_bytes) < content_len and len(body_bytes) < 262144:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=5)
            if not chunk:
                break
            body_bytes += chunk

        if path.startswith("/health"):
            payload = {
                "status": "ok",
                "logged_in": runtime_status["logged_in"],
                "monitor_state": runtime_status["monitor_state"],
                "last_poll": runtime_status["last_poll"],
                "questions": runtime_status["questions"],
            }
            writer.write(_http_response(200, "application/json", json.dumps(payload)))
            await writer.drain()
            return

        if path == "/" and method == "GET":
            logs_html = html.escape("\n".join(recent_logs[-40:]))
            q_rows = "".join(
                f"<tr><td><code>{html.escape(k)}</code></td><td>{html.escape(str(v))}</td></tr>"
                for k, v in runtime_status["questions"].items()
            )
            page_html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>GA6 Agent</title>
            <meta http-equiv="refresh" content="15">
            <style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;background:#0f172a;color:#e2e8f0}}
            a{{color:#38bdf8}} table{{width:100%;border-collapse:collapse;margin:1rem 0}} td,th{{border:1px solid #334155;padding:8px;text-align:left}}
            pre{{background:#1e293b;padding:1rem;border-radius:8px;overflow:auto;max-height:380px}}</style></head>
            <body>
            <h1>GA6 Autonomous Agent</h1>
            <p><strong>State:</strong> {html.escape(str(runtime_status['monitor_state']))} |
               <strong>Logged in:</strong> {runtime_status['logged_in']} ({html.escape(mask_email(runtime_status['user_email']))}) |
               <strong>Last poll:</strong> {html.escape(str(runtime_status['last_poll']))}</p>
            <p><a href="/setup">Configure / Update GA6 Login Session</a> | <a href="/health">/health JSON</a></p>
            <h2>Questions</h2>
            <table><tr><th>ID</th><th>Status</th></tr>{q_rows or '<tr><td colspan="2">No questions scanned yet</td></tr>'}</table>
            <h2>Recent Logs</h2>
            <pre>{logs_html}</pre>
            </body></html>"""
            writer.write(_http_response(200, "text/html", page_html))
            await writer.drain()
            return

        if path.startswith("/setup"):
            msg = ""
            if method == "POST":
                form = parse_qs(body_bytes.decode("utf-8", errors="replace"))
                token = (form.get("token", [""])[0]).strip()
                user_raw = (form.get("user_json", [""])[0]).strip()
                if token != DASHBOARD_TOKEN:
                    msg = "<p style='color:#f87171'>Invalid dashboard token.</p>"
                else:
                    parsed = parse_user_json(user_raw)
                    if not parsed:
                        msg = "<p style='color:#f87171'>Invalid JSON: must contain email and quizSign.</p>"
                    else:
                        save_user_data(parsed)
                        auth_updated_event.set()
                        log(f"Updated GA6 login session via /setup for {mask_email(parsed.get('email'))}.")
                        msg = "<p style='color:#4ade80'>Session saved! Agent will log in and start monitoring immediately.</p>"

            setup_html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>GA6 Setup</title>
            <style>body{{font-family:system-ui,sans-serif;max-width:750px;margin:2rem auto;padding:0 1rem;background:#0f172a;color:#e2e8f0}}
            input,textarea{{width:100%;padding:8px;margin:6px 0 14px;background:#1e293b;color:#e2e8f0;border:1px solid #334155;border-radius:6px}}
            button{{padding:10px 18px;background:#2563eb;color:white;border:none;border-radius:6px;cursor:pointer}}
            a{{color:#38bdf8}}</style></head>
            <body>
            <h1>Configure GA6 Login Session</h1>
            {msg}
            <ol>
              <li>Open <a href="{html.escape(GA6_URL)}" target="_blank">{html.escape(GA6_URL)}</a> in your browser and sign in with Google.</li>
              <li>Open DevTools Console (<code>F12</code>) and run: <code>copy(localStorage.getItem("user"))</code></li>
              <li>Paste the copied JSON and your dashboard token (printed in container logs) below.</li>
            </ol>
            <form method="POST" action="/setup">
              <label>Dashboard Token</label>
              <input type="password" name="token" required>
              <label>localStorage user JSON</label>
              <textarea name="user_json" rows="6" required placeholder='{{"email":"...","quizSign":"..."}}'></textarea>
              <button type="submit">Save Session & Start Monitoring</button>
            </form>
            <p><a href="/">Back to Dashboard</a></p>
            </body></html>"""
            writer.write(_http_response(200, "text/html", setup_html))
            await writer.drain()
            return

        writer.write(_http_response(404, "text/plain", "Not Found"))
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def start_dashboard_server() -> asyncio.AbstractServer | None:
    if PORT <= 0:
        return None
    server = await asyncio.start_server(handle_http_client, "0.0.0.0", PORT)
    log(f"Status dashboard listening on http://0.0.0.0:{PORT}")
    print(f"[STARTUP] Dashboard /setup token: {DASHBOARD_TOKEN}", flush=True)
    return server


# -------------------------
# Browser Auth & Monitor
# -------------------------


async def ensure_authenticated(page: Page) -> bool:
    """Ensure GA6 localStorage.user is populated and page displays logged-in questions."""
    try:
        ls_raw = await page.evaluate("() => localStorage.getItem('user')")
    except Exception:
        ls_raw = None

    ls_user = parse_user_json(ls_raw or "")
    saved_user = load_saved_user()

    if ls_user:
        if not USER_FILE.exists():
            save_user_data(ls_user)
        runtime_status["logged_in"] = True
        runtime_status["user_email"] = ls_user.get("email")
        return True

    if saved_user:
        log(f"Injecting saved GA6 session for {mask_email(saved_user.get('email'))}...")
        await page.evaluate(
            "val => localStorage.setItem('user', val)",
            json.dumps(saved_user),
        )
        await page.reload(wait_until="networkidle")
        await asyncio.sleep(2)
        ls_after = parse_user_json((await page.evaluate("() => localStorage.getItem('user')")) or "")
        if ls_after:
            runtime_status["logged_in"] = True
            runtime_status["user_email"] = ls_after.get("email")
            return True

    runtime_status["logged_in"] = False
    runtime_status["user_email"] = None
    return False


async def launch_browser_context(p, headless: bool) -> BrowserContext:
    """Launch persistent Chromium context, falling back to system Chrome/Edge if needed."""
    launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
    channels = [BROWSER_CHANNEL] if BROWSER_CHANNEL else [None, "chrome", "msedge"]
    last_err: Exception | None = None
    for ch in channels:
        kwargs: dict[str, Any] = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": headless,
            "viewport": {"width": 1440, "height": 900},
            "args": launch_args,
        }
        if ch:
            kwargs["channel"] = ch
        try:
            return await p.chromium.launch_persistent_context(**kwargs)
        except Exception as e:
            last_err = e
            log(f"Browser launch failed (channel={ch or 'bundled'}): {e}")
    raise RuntimeError(f"Could not launch any Chromium browser: {last_err}")


async def run_login_mode() -> None:
    async with async_playwright() as p:
        context = await launch_browser_context(p, headless=False)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(GA6_URL, wait_until="networkidle")
        log("LOGIN MODE: Sign into your IITM account in the opened Chromium window...")
        while True:
            ls_raw = await page.evaluate("() => localStorage.getItem('user')")
            parsed = parse_user_json(ls_raw or "")
            if parsed and await page.locator("details[data-question]").count() > 0:
                save_user_data(parsed)
                log(
                    f"Login captured for {mask_email(parsed.get('email'))} "
                    f"and saved to {USER_FILE}. You can now deploy or run agent.py!"
                )
                break
            await asyncio.sleep(1)
        await context.close()


def _backoff_ready(state: dict[str, Any], key: str, short_window: bool = False) -> bool:
    info = state["attempts"].get(key)
    if not info:
        return True
    count = int(info.get("count", 0))
    last_ts = float(info.get("last_ts", 0))
    wait_sec = min(120 if short_window else 900, 30 * (2 ** min(count - 1, 5)))
    return (time.time() - last_ts) >= wait_sec


def _record_attempt(state: dict[str, Any], key: str, solved: bool, summary: str = "") -> None:
    if solved:
        state["solved"][key] = {
            "solved_at": datetime.now(timezone.utc).isoformat(),
            "summary": summary[:400],
        }
        state["attempts"].pop(key, None)
    else:
        prev = state["attempts"].get(key, {})
        state["attempts"][key] = {
            "count": int(prev.get("count", 0)) + 1,
            "last_ts": time.time(),
            "last_error": summary[:400],
        }
    save_state(state)


async def monitor_forever() -> None:
    await start_dashboard_server()
    state = load_state()

    async with async_playwright() as p:
        while True:
            context = await launch_browser_context(p, headless=HEADLESS)
            page = context.pages[0] if context.pages else await context.new_page()
            main_logs: list[dict[str, Any]] = []
            attach_network_logger(page, main_logs)

            start_ts = time.monotonic()
            last_reload_ts = start_ts
            log(f"Browser started (headless={HEADLESS}). Monitoring {GA6_URL} every {POLL_INTERVAL_SEC}s...")

            try:
                await page.goto(GA6_URL, wait_until="networkidle", timeout=45000)
            except Exception as e:
                log(f"Initial page load error: {e}")

            while time.monotonic() - start_ts < RECYCLE_BROWSER_HOURS * 3600:
                try:
                    runtime_status["last_poll"] = datetime.now(timezone.utc).isoformat()

                    if auth_updated_event.is_set():
                        auth_updated_event.clear()
                        await page.goto(GA6_URL, wait_until="networkidle", timeout=45000)

                    if not await ensure_authenticated(page):
                        runtime_status["monitor_state"] = "waiting_for_auth"
                        log(
                            f"Waiting for GA6 login session. Open http://localhost:{PORT}/setup "
                            f"or set EXAM_USER_JSON / run --login."
                        )
                        try:
                            await asyncio.wait_for(auth_updated_event.wait(), timeout=15)
                        except asyncio.TimeoutError:
                            pass
                        continue

                    if time.monotonic() - last_reload_ts >= PAGE_RELOAD_INTERVAL_SEC:
                        log("Periodic page reload to detect newly added GA6 questions...")
                        await page.reload(wait_until="networkidle", timeout=45000)
                        last_reload_ts = time.monotonic()
                        await asyncio.sleep(2)

                    cards = page.locator("details[data-question]")
                    card_count = await cards.count()
                    if card_count == 0:
                        runtime_status["monitor_state"] = "loading_questions"
                        log("No question cards rendered yet; reloading...")
                        await page.reload(wait_until="networkidle", timeout=45000)
                        await asyncio.sleep(POLL_INTERVAL_SEC)
                        continue

                    runtime_status["monitor_state"] = "monitoring"
                    q_summary: dict[str, str] = {}

                    for i in range(card_count):
                        card = cards.nth(i)
                        qid = await card.get_attribute("data-question")
                        if not qid:
                            continue

                        if qid in SKIP_QUESTIONS:
                            q_summary[qid] = "skipped (configured)"
                            continue

                        card_classes = (await card.get_attribute("class")) or ""
                        is_solved_badge = "solved" in card_classes.split()

                        if qid == "q-night-chart-server":
                            refresh_btn = card.locator("button:has-text('Refresh status')").first
                            if await refresh_btn.count() > 0 and await refresh_btn.is_enabled():
                                await refresh_btn.click()
                                await asyncio.sleep(1.2)

                            status_el = page.locator("#q-night-chart-server-status")
                            controls_el = page.locator("#q-night-chart-server-controls")
                            status_txt = await status_el.inner_text() if await status_el.count() > 0 else ""
                            controls_open = await controls_el.is_visible() if await controls_el.count() > 0 else False
                            q_summary[qid] = status_txt

                            if not controls_open or "No chart currently available" in status_txt:
                                continue

                            # Open now! Key by deadline string so a new chart window in the future is also solved.
                            m = re.search(r"Deadline:\s*([^\n]+?IST)", status_txt)
                            window_key = f"{qid}:{m.group(1).strip() if m else 'active'}"
                            if window_key in state["solved"] and "Best score: 1" in status_txt:
                                continue

                            if not _backoff_ready(state, window_key, short_window=True):
                                continue

                            solved, fb = await solve_question(context, page, card, qid, main_logs)
                            _record_attempt(state, window_key, solved, fb)
                        else:
                            # Any new or other question on the GA6 page
                            if is_solved_badge or qid in state["solved"]:
                                q_summary[qid] = "solved"
                                continue

                            q_summary[qid] = "open / unsolved"
                            if not _backoff_ready(state, qid, short_window=False):
                                continue

                            solved, fb = await solve_question(context, page, card, qid, main_logs)
                            _record_attempt(state, qid, solved, fb)

                    runtime_status["questions"] = q_summary

                except Exception as e:
                    log(f"Monitor loop error: {e}")

                await asyncio.sleep(POLL_INTERVAL_SEC)

            try:
                await context.close()
            except Exception:
                pass
            log(f"Recycled Chromium after {RECYCLE_BROWSER_HOURS}h to keep RAM clean.")


async def main() -> None:
    if "--login" in sys.argv:
        await run_login_mode()
        return
    await monitor_forever()


if __name__ == "__main__":
    asyncio.run(main())
