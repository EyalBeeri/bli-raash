"""The editor step: one headless CLI call (Claude Code, falling back to Antigravity CLI on your Google subscription)
decides what each new item is and writes the stories."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import sources
import store

ROOT = Path(__file__).parent
# Claude Code models (used whenever CLAUDE_CODE_OAUTH_TOKEN is active — no code change needed to switch back):
MODEL = "sonnet"
TRIAGE_MODEL = "haiku"  # cheap first pass: drops only the obvious, so the editor sees real candidates

# Antigravity CLI (`agy`) subscription models, chosen for accuracy + subscription quota efficiency:
# - Editor: Gemini 4 Neon (Medium) is the flagship Gemini 4 sweet-spot reasoning model. If Neon's 5-hour/weekly
#   frontier bucket ever runs out, falls back to Gemini Helium (High) / Gemini 4 Hydrogen (High), which draw from
#   the separate everyday quota pool so the feed never pauses.
# - Triage: Gemini Helium (Low) (launched Dec 2026) — fast, separate non-Neon quota pool, only drops blatant junk.
AGY_MODELS = [os.environ["AGY_MODEL"]] if os.environ.get("AGY_MODEL") else [
    "gemini-4-neon-medium",
    "gemini-helium-high",
    "gemini-4-hydrogen-high",
]
AGY_TRIAGE_MODELS = [os.environ["AGY_TRIAGE_MODEL"]] if os.environ.get("AGY_TRIAGE_MODEL") else [
    "gemini-helium-low",
    "gemini-4-hydrogen-low",
]
# Optional override: "auto" (default: try Claude first, fall back to agy), "claude", or "agy".
LLM_PROVIDER = (os.environ.get("LLM_PROVIDER") or "auto").lower()
_claude_unavailable = False  # set after Claude fails in this process so later calls go straight to agy
_skip_agy_models = set()     # models unavailable/exhausted on this account during this run
FULL_CONTEXT_HOURS = 12  # older stories are shown to the editor by headline only
MAX_BATCH = 60          # new items per call; halved after each failed attempt
MAX_ATTEMPTS = 3        # an item the editor fails on this many times is dropped
CONTEXT_HOURS = 48      # existing stories shown to the editor (same window as the page)
TOPICS = ["ביטחון", "מדיני", "פוליטיקה", "משפט", "כלכלה", "חברה", "בריאות", "סביבה ותשתיות", "עולם"]
CUT_CATEGORIES = ["פשיעה ותאונות", "דעות ופרשנות", "קמפיין וסקרים", "השערות ודיווחים לא מאומתים",
                  "חדשות חוץ", "ספורט", "תרבות ופנאי", "צרכנות ולייף סטייל", "עסקים ושוק ההון", "אחר"]

SYSTEM = """You are the editor of "בלי רעש", a calm Hebrew news feed for Israeli readers who want to know what matters without drama, fear-mongering or bias.

You receive (1) the stories already in the feed and (2) new raw items scraped from Israeli outlets. For every new item, decide what it is, and write or update stories, strictly following the editorial rules below. Respond only through the JSON schema.

For each new item (by its index i) choose exactly one action:
- "cut": the item fails the test. Give cut_category (one of the listed cut categories) and cut_reason (Hebrew, at most 10 words).
- "attach": the item is about a story already in the feed and adds no material new fact (minor sub-details, secondary quotes, ceremonial greetings/condemnations, or local tactical updates that don't change the overall picture are "attach", NOT "story"). Set story to that story's id.
- "story": the item passes the test. Set story to an existing story id when it is the same event and adds a material new fact, or to a new key ("new1", "new2", ...) for a new story. Items about the same new event share one key.

UNCONFIRMED REPORTS are items cut earlier because only one outlet reported them. When a new item from a different outlet reports the same thing, the report is now confirmed: make it a story and list the report's id (u0, u1, ...) in that story's confirms.

Then, in stories, output one entry for every new key and for every existing story that received a material new fact, with its complete current text (not a diff): headline, summary, topic, urgent.
- Keep summaries tight and brief: 2–3 short, single-clause sentences, typically 20–40 words and NEVER more than 50 words (even for complex events or after multiple updates). Never chain 3–4 clauses into one long sentence, and omit ceremonial remarks and minor sub-incidents.
- When updating an existing story, rewrite it to the current state of affairs and replace old details rather than accumulating new ones; keep it within 20–45 words.
- Set urgent=true ONLY for rare emergencies that justify buzzing the reader's phone immediately (Home Front Command instruction changes, major war escalation/ceasefire, or sudden nationwide shutdown such as closing Ben Gurion Airport / general strike). Protests, highway/Ayalon blocks, localized train disruptions, arrests, and political statements are ALWAYS urgent=false.
- Use only facts from the items and the existing story. Never invent or infer facts.
- Attribute a claim to the speaker or body that made it ("צה"ל מסר", "נתניהו אמר"). Never name the outlets in a headline or summary: the page already lists the outlets under every story, so "לפי ynet" only adds noise. The one exception: when outlets give different versions of a fact, say who reported which.
- Many outlets covering something is not a reason to include it.
- All text is Hebrew.

EDITORIAL RULES:
"""

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "i": {"type": "integer"},
            "action": {"type": "string", "enum": ["cut", "attach", "story"]},
            "story": {"type": "string"},
            "cut_category": {"type": "string", "enum": CUT_CATEGORIES},
            "cut_reason": {"type": "string"},
        }, "required": ["i", "action"]}},
        "stories": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string"},
            "headline": {"type": "string"},
            "summary": {"type": "string"},
            "topic": {"type": "string", "enum": TOPICS},
            "urgent": {"type": "boolean"},
            "confirms": {"type": "array", "items": {"type": "string"}},
        }, "required": ["key", "headline", "summary", "topic", "urgent"]}},
    },
    "required": ["items", "stories"],
}


def _il(iso):
    return datetime.fromisoformat(iso).astimezone(ZoneInfo("Asia/Jerusalem")).strftime("%d.%m %H:%M")


UNCONFIRMED = "השערות ודיווחים לא מאומתים"


TRIAGE_SYSTEM = """You pre-screen raw news items for "בלי רעש", a calm Hebrew news feed for Israeli readers. A stronger editor decides afterwards; your only job is to remove items that obviously do not belong, to save its time.

Mark an item "drop" ONLY when it plainly is one of: sports; culture, TV, celebrities, gossip; lifestyle, food, travel, consumer tips; horoscope; sponsored content; opinion columns, analysis and interviews; daily election-campaign news (polls, attacks between politicians, candidates joining or leaving lists, campaign ads); a single crime, accident or personal tragedy with no instruction to the public; routine foreign politics, crime abroad or curiosities; business news about a single company.

Everything else is "keep": government and court decisions, security events, the economy, safety instructions, significant world events, anything that might relate to one of the existing stories, and anything you are not sure about. When in doubt, keep.

For each "drop" give cut_category (one of the listed categories) and cut_reason (Hebrew, at most 8 words)."""

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
        "i": {"type": "integer"},
        "decision": {"type": "string", "enum": ["keep", "drop"]},
        "cut_category": {"type": "string", "enum": CUT_CATEGORIES},
        "cut_reason": {"type": "string"},
    }, "required": ["i", "decision"]}}},
    "required": ["items"],
}


def triage(stories, items, log=print):
    """Returns ({index: (cut_category, cut_reason)} for obvious drops, cost)."""
    lines = ["EXISTING STORY HEADLINES:"] + [f"- {s['headline']}" for s in stories] + ["", "NEW ITEMS (i | outlet | title | summary):"]
    lines += [f"{i} | {it['source']} | {it['title']} | {(it['summary'] or '')[:160]}" for i, it in enumerate(items)]
    out, cost = _llm_json(TRIAGE_MODEL, AGY_TRIAGE_MODELS, TRIAGE_SYSTEM, "\n".join(lines), TRIAGE_SCHEMA,
                          "Pre-screen the new items according to your instructions.", log=log)
    drops = {}
    for d in out["items"]:
        i = d.get("i")
        if isinstance(i, int) and 0 <= i < len(items) and d.get("decision") == "drop":
            drops[i] = (d.get("cut_category") or "אחר", d.get("cut_reason") or "")
    return drops, cost


def build_context(stories):
    """The feed so far. It goes into the system prompt, which is cached, so runs that don't change any
    story re-read it from the cache instead of paying for it again. Stable order keeps it cacheable."""
    lines = ["EXISTING STORIES IN THE FEED (id | last update | headline | summary; older stories by headline only):"]
    recent = (datetime.now(timezone.utc) - timedelta(hours=FULL_CONTEXT_HOURS)).isoformat(timespec="seconds")
    for s in sorted(stories, key=lambda s: s["id"]):
        tail = f" | {s['summary']}" if s["updated"] >= recent else ""
        lines.append(f"{s['id']} | {_il(s['updated'])} | {s['headline']}{tail}")
    if not stories:
        lines.append("(none yet)")
    return "\n".join(lines)


def build_input(items, unconfirmed=()):
    lines = []
    if unconfirmed:
        lines.append("UNCONFIRMED REPORTS (id | outlet | time | title):")
        for n, u in enumerate(unconfirmed):
            lines.append(f"u{n} | {u['source']} | {_il(store.item_time(u))} | {u['title']}")
        lines.append("")
    lines.append("NEW ITEMS (i | outlet | time | title | summary):")
    for i, it in enumerate(items):
        lines.append(f"{i} | {it['source']} | {_il(store.item_time(it))} | {it['title']} | {it['summary'] or ''}")
    return "\n".join(lines)


def call_claude(context, user_input, log=print):
    system = SYSTEM + (ROOT / "rules.md").read_text(encoding="utf-8") + "\n\n" + context
    return _llm_json(MODEL, AGY_MODELS, system, user_input, SCHEMA,
                     "Process the new items according to your instructions.", log=log)


def call_llm(system, user_input, schema, prompt, log=print):
    """Shared entry point for calibration/scoring scripts using the main editor model."""
    return _llm_json(MODEL, AGY_MODELS, system, user_input, schema, prompt, log=log)


def _agy_bin():
    found = shutil.which("agy")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / "agy",
                      Path(os.environ.get("LOCALAPPDATA") or "") / "agy" / "bin" / "agy.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def has_agy_auth():
    """True when Antigravity CLI (`agy`) is available and configured (CI bundle or local install)."""
    if os.environ.get("AGY_AUTH_READY") or os.environ.get("AGY_AUTH_BUNDLE"):
        return True
    return not os.environ.get("GITHUB_ACTIONS") and _agy_bin() is not None


def _llm_json(claude_model, agy_models, system, user_input, schema, prompt, log=print):
    """Try Claude Code CLI first when configured; fall back to Antigravity CLI (`agy`) on failure."""
    global _claude_unavailable
    in_ci = bool(os.environ.get("GITHUB_ACTIONS"))
    has_claude = LLM_PROVIDER != "agy" and (
        bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")) or (not in_ci and shutil.which("claude") is not None)
    )
    has_agy = LLM_PROVIDER != "claude" and has_agy_auth()

    if has_claude and not _claude_unavailable:
        try:
            return _claude_json(claude_model, system, user_input, schema, prompt)
        except Exception as e:
            if not has_agy:
                raise
            _claude_unavailable = True
            log(f"Claude unavailable ({str(e)[:120]}); falling back to Antigravity CLI (agy)")
    elif not has_agy:
        raise RuntimeError("no subscription credentials configured (CLAUDE_CODE_OAUTH_TOKEN or AGY_AUTH_BUNDLE)")

    candidates = [m for m in agy_models if m not in _skip_agy_models] or list(agy_models)
    last_err = None
    for idx, amodel in enumerate(candidates):
        try:
            return _agy_json(amodel, system, user_input, schema, prompt)
        except Exception as e:
            last_err = e
            msg = str(e).lower()
            # Model unavailable on plan or quota bucket temporarily exhausted -> drop to next model tier.
            if any(k in msg for k in ("not recognized", "not available", "404", "429", "quota", "limit",
                                      "capacity", "overloaded", "exhausted", "resource_exhausted", "503")) and idx + 1 < len(candidates):
                if any(k in msg for k in ("not recognized", "not available", "404", "quota", "limit", "exhausted")):
                    _skip_agy_models.add(amodel)
                log(f"agy model {amodel} unavailable ({str(e)[:100]}); trying {candidates[idx + 1]}")
                continue
            raise
    raise last_err


def _agy_json(model, system, user_input, schema, prompt):
    """Run one stateless structured-JSON turn with Antigravity CLI (`agy`) using stream-json + --json-schema."""
    agy = _agy_bin()
    if not agy:
        raise RuntimeError("agy CLI binary not found")

    full_prompt = (
        f"{system}\n\n"
        "IMPORTANT: Do NOT call any tools or read/write any files. "
        "Answer strictly from the text below and conform to the enforced JSON schema.\n\n"
        f"{prompt}\n\n{user_input}"
    )
    msg_line = json.dumps({"event": "user", "message": {"content": full_prompt}}, ensure_ascii=False) + "\n"

    with tempfile.TemporaryDirectory(prefix="bli_agy_") as tmp:
        tmp_path = Path(tmp)
        schema_path = tmp_path / "schema.json"
        settings_path = tmp_path / "settings.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        # Session-only settings: strict permission mode soft-denies any accidental tool attempt in headless mode.
        settings_path.write_text(json.dumps({
            "toolPermission": "strict",
            "agentMode": "",
            "disableSlashCommands": True,
        }), encoding="utf-8")

        env = os.environ.copy()
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        if os.environ.get("GITHUB_ACTIONS"):
            env["DBUS_SESSION_BUS_ADDRESS"] = ""
        # Ensure subscription quota is used, never accidental API key billing.
        env.pop("GEMINI_API_KEY", None)
        env.pop("GOOGLE_API_KEY", None)

        cmd = [
            agy,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", str(schema_path),
            "--model", model,
            "--disable-slash-commands",
            "--print-timeout", "10m",
            "--settings", str(settings_path),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=tmp,
            env=env,
        )
        stderr_lines = []
        auth_failed = threading.Event()

        def _watch_stderr():
            for err_line in proc.stderr:
                stderr_lines.append(err_line)
                if "Authentication required" in err_line or "Waiting for authentication" in err_line:
                    auth_failed.set()
                    proc.kill()

        watcher = threading.Thread(target=_watch_stderr, daemon=True)
        watcher.start()
        try:
            proc.stdin.write(msg_line)
            proc.stdin.close()

            result_obj = None
            stdout_tail = []
            for line in proc.stdout:
                s = line.strip()
                if not s:
                    continue
                stdout_tail.append(s)
                if len(stdout_tail) > 10:
                    stdout_tail.pop(0)
                if "Authentication required" in s or "Waiting for authentication" in s:
                    auth_failed.set()
                    proc.kill()
                    break
                try:
                    ev = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") == "result":
                    result_obj = ev.get("result") or {}

            watcher.join(timeout=5)
            rc = proc.wait(timeout=30)
        except Exception:
            proc.kill()
            proc.wait()
            raise

    stderr_text = "".join(stderr_lines)
    if auth_failed.is_set() or "Authentication required" in stderr_text:
        raise RuntimeError("agy authentication required (AGY_AUTH_BUNDLE missing or expired)")
    if not result_obj:
        raise RuntimeError(f"agy returned no result (exit {rc}): {' '.join(stdout_tail)[-400:]} {stderr_text[-400:]}")
    if result_obj.get("status") != "SUCCESS":
        raise RuntimeError(f"agy failed ({result_obj.get('status')}): {str(result_obj.get('error') or result_obj.get('response'))[:500]}")
    structured = result_obj.get("structured_output")
    if not structured and isinstance(result_obj.get("response"), str):
        structured = json.loads(result_obj["response"])
    if not isinstance(structured, dict):
        raise RuntimeError(f"agy returned empty structured_output: {str(result_obj)[:500]}")
    return structured, 0.0


def _claude_json(model, system, user_input, schema, prompt):
    cmd = ["claude", "-p", prompt, "--model", model, "--tools", "", "--system-prompt", system,
           "--json-schema", json.dumps(schema, ensure_ascii=False),
           "--output-format", "json", "--no-session-persistence"]
    r = subprocess.run(cmd, input=user_input, capture_output=True, text=True, encoding="utf-8", timeout=900)
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"editor returned non-JSON (exit {r.returncode}): {r.stdout[-500:]} {r.stderr[-500:]}")
    if out.get("is_error") or not out.get("structured_output"):
        raise RuntimeError(f"editor failed: {out.get('subtype')} {str(out.get('result'))[:500]}")
    return out["structured_output"], out.get("total_cost_usd")


def run_once(con, log=print):
    """Process one batch of new items. Returns number of items processed."""
    worst = con.execute("SELECT MAX(attempts) FROM items WHERE status='new'").fetchone()[0] or 0
    items = con.execute(
        "SELECT * FROM items WHERE status='new' ORDER BY attempts DESC, COALESCE(published, first_seen) LIMIT ?",
        (max(5, MAX_BATCH >> min(worst, 3)),)).fetchall()
    if not items:
        return 0
    since = (datetime.now(timezone.utc) - timedelta(hours=CONTEXT_HOURS)).isoformat(timespec="seconds")
    stories = [store.story_dict(r) for r in con.execute(
        "SELECT * FROM stories WHERE COALESCE(touched, updated) >= ? ORDER BY updated DESC", (since,))]
    existing = {s["id"]: s for s in stories}
    unconfirmed = con.execute(
        "SELECT * FROM items WHERE status='cut' AND cut_category=? AND COALESCE(published, first_seen) >= ? "
        "ORDER BY COALESCE(published, first_seen) DESC LIMIT 30",
        (UNCONFIRMED, (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat(timespec="seconds"))).fetchall()

    try:
        drops, triage_cost = triage(stories, items, log=log)
    except Exception as e:  # the first pass is an optimization; without it the editor sees everything
        drops, triage_cost = {}, 0
        log(f"triage failed, editor sees all items: {type(e).__name__}: {str(e)[:120]}")
    for i, (cat, reason) in drops.items():
        con.execute("UPDATE items SET status='cut', cut_category=?, cut_reason=?, processed_at=? WHERE url=?",
                    (cat, reason, store.now_iso(), items[i]["url"]))
    total = len(items)
    items = [it for i, it in enumerate(items) if i not in drops]
    if not items:
        con.commit()
        log(f"triage: {total} items, all dropped; cost ${triage_cost or 0:.3f}")
        return total

    try:
        result, cost = call_claude(build_context(stories), build_input(items, unconfirmed), log=log)
    except Exception as e:
        if not _is_outage_error(e):
            _note_attempt(con, items)
        raise
    cost = (cost or 0) + (triage_cost or 0)
    written = {s["key"]: s for s in result["stories"]}
    ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    key_to_id, members = {}, {}
    decided = set()

    for d in result["items"]:
        i = d.get("i")
        if not isinstance(i, int) or not 0 <= i < len(items) or i in decided:
            continue
        it = items[i]
        act, key = d["action"], d.get("story", "")
        if act == "cut":
            con.execute("UPDATE items SET status='cut', cut_category=?, cut_reason=?, processed_at=? WHERE url=?",
                        (d.get("cut_category", "אחר"), d.get("cut_reason", ""), store.now_iso(), it["url"]))
            decided.add(i)
        elif act == "attach" and key in existing:
            members.setdefault(key, []).append(it)
            decided.add(i)
        elif act == "story" and key in written:
            members.setdefault(key, []).append(it)
            decided.add(i)
        # "story" on an existing id without its rewrite would lose the new fact: leave undecided, retry.

    # A confirmed report joins the story that confirmed it, as an extra source.
    for key, w in written.items():
        if key not in members:
            continue
        for u in w.get("confirms") or []:
            if u.startswith("u") and u[1:].isdigit() and int(u[1:]) < len(unconfirmed):
                rep = unconfirmed[int(u[1:])]
                if rep["url"] not in {it["url"] for it in members[key]}:
                    members[key].append(rep)

    for key, its in members.items():
        new_sources = [{"name": it["source"], "url": it["url"]} for it in its]
        latest = max(store.item_time(it) for it in its)
        if key in existing:
            s = existing[key]
            srcs = s["sources"] + [x for x in new_sources if x["url"] not in {y["url"] for y in s["sources"]}]
            if key in written:   # material update: new text, moves to the top of the feed
                w = written[key]
                # An item processed late can carry a publish time older than the story; it still moves the story up.
                upd = latest if latest > s["updated"] else store.now_iso()
                con.execute("""UPDATE stories SET headline=?, summary=?, topic=?, urgent=?, clean=1,
                               updated=?, touched=?, updates=updates+1, sources=? WHERE id=?""",
                            (w["headline"], w["summary"], w["topic"],
                             int(w["urgent"]), upd, store.now_iso(), json.dumps(srcs, ensure_ascii=False), key))
            else:                # attach: same facts, another outlet
                # A story becomes visible once it is confirmed (sources.confirmed); show it at the confirmation time.
                before = {x["name"] for x in s["sources"]}
                after = {x["name"] for x in srcs}
                # A confirming item processed late can carry an older time; the story still surfaces now.
                confirmed_at = latest if latest > s["updated"] else store.now_iso()
                upd = confirmed_at if not sources.confirmed(before) and sources.confirmed(after) else s["updated"]
                con.execute("UPDATE stories SET sources=?, touched=?, updated=? WHERE id=?",
                            (json.dumps(srcs, ensure_ascii=False), store.now_iso(), upd, key))
            sid = key
        else:
            w = written[key]
            sid = key_to_id.setdefault(key, f"s{ts}{len(key_to_id)}")
            created = min(store.item_time(it) for it in its)
            con.execute("""INSERT INTO stories(id, headline, summary, action, topic, impact, urgent, created, updated, touched, sources, clean)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,1)""",
                        (sid, w["headline"], w["summary"], "", w["topic"], "[]",   # action/impact: retired, columns kept
                         int(w["urgent"]), created, latest, store.now_iso(), json.dumps(new_sources, ensure_ascii=False)))
        for it in its:
            con.execute("UPDATE items SET status='story', story_id=?, processed_at=? WHERE url=?",
                        (sid, store.now_iso(), it["url"]))

    # Items the editor skipped or mis-referenced get retried, then dropped.
    _note_attempt(con, [it for i, it in enumerate(items) if i not in decided])
    n_story = sum(len(v) for v in members.values())
    log(f"editor: {total} items, {len(drops)} dropped by triage; {len(items)} edited -> {n_story} in stories, {len(decided) - n_story} cut, "
        f"{len(items) - len(decided)} undecided; {len(written)} stories written; cost ${cost or 0:.3f}")
    return len(items)


# Outlet names as they appear in story text. "דבר" is left out on purpose: it is an everyday word.
OUTLET_WORDS = ["ynet", "הארץ", "ישראל היום", "מעריב", "כאן", "וואלה", "N12", "גלובס", "Times of Israel", "ערוץ 12", "ערוץ 13"]
_OUTLET_RE = re.compile(r"(?<!\w)(?:ב-|ל-|ו|ב)?(?:%s)(?!\w)" % "|".join(map(re.escape, OUTLET_WORDS)))

REWRITE_SYSTEM = """You edit "בלי רעש", a calm Hebrew news feed. The page lists the outlets that reported each story under it, so naming them inside the text ("לפי ynet", "לפי כאן וגלובס", "דווח ב-N12", "הדיווח הופיע ב-ynet") is noise.

For every story below, return its headline and summary with those outlet attributions removed. Change as little as possible: delete the attribution, or reword the clause around it so the Hebrew stays natural. Keep every fact, number and quote, and keep attribution to speakers and bodies ("צה"ל מסר", "נתניהו אמר", "לפי משרד הבריאות", "לפי רויטרס"). If the text says that outlets gave different versions of a fact, keep the outlet names for those versions. Never add facts. Return every story, unchanged if it has nothing to remove."""

REWRITE_SCHEMA = {"type": "object", "properties": {"stories": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "headline": {"type": "string"}, "summary": {"type": "string"},
}, "required": ["id", "headline", "summary"]}}}, "required": ["stories"]}


def rewrite_old(con, log=print, batch=30):
    """Stories written before the no-outlet-names rule get their text rewritten, once each. Returns how many changed."""
    since = (datetime.now(timezone.utc) - timedelta(hours=CONTEXT_HOURS)).isoformat(timespec="seconds")
    rows = con.execute("SELECT id, headline, summary FROM stories WHERE COALESCE(clean, 0)=0 AND updated >= ? "
                       "ORDER BY updated DESC LIMIT ?", (since, batch)).fetchall()
    todo = {r["id"]: r for r in rows if _OUTLET_RE.search(r["headline"] + " " + r["summary"])}
    changed, cost = 0, 0
    if todo:
        lines = [f"{r['id']} | {r['headline']} | {r['summary']}" for r in todo.values()]
        out, cost = _llm_json(MODEL, AGY_MODELS, REWRITE_SYSTEM, "STORIES (id | headline | summary):\n" + "\n".join(lines),
                              REWRITE_SCHEMA, "Rewrite the stories according to your instructions.", log=log)
        for s in out["stories"]:
            r = todo.get(s.get("id"))
            # An unknown id or a suspiciously short rewrite keeps the old text.
            if not r or not s.get("headline") or len(s.get("summary", "")) < 0.5 * len(r["summary"]):
                continue
            if (s["headline"], s["summary"]) != (r["headline"], r["summary"]):
                con.execute("UPDATE stories SET headline=?, summary=? WHERE id=?", (s["headline"], s["summary"], r["id"]))
                changed += 1
    # Every story looked at is done, rewritten or not, so no story is paid for twice.
    ids = [r["id"] for r in rows]
    if ids:
        con.execute("UPDATE stories SET clean=1 WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
    con.commit()
    if todo:
        log(f"rewrite: {len(todo)} older stories named outlets, {changed} rewritten; cost ${cost or 0:.3f}")
    return changed


MAX_SUMMARY_WORDS = 52

TRIM_SYSTEM = """You edit "בלי רעש", a calm, concise Hebrew news feed. The summaries below are too wordy.

Condense each story's summary to 2–3 short, direct Hebrew sentences of 22–42 words total (never over 48 words):
- Keep the core event, key numbers/decisions, practical takeaway, and speaker/body attributions ("צה"ל מסר", "לפי המשטרה").
- Drop ceremonial filler, minor sub-incidents, secondary quotes, and long multi-clause chains.
- Never invent facts and never name Israeli news outlets inside the text (unless outlets report conflicting versions).
- Keep the headline unchanged unless trimming requires a minor fix (at most 12 words)."""

TRIM_SCHEMA = {"type": "object", "properties": {"stories": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "summary": {"type": "string"},
}, "required": ["id", "summary"]}}}, "required": ["stories"]}


def trim_long(con, log=print, batch=20):
    """Condense recent stories whose summary exceeded MAX_SUMMARY_WORDS so the feed stays crisp."""
    since = (datetime.now(timezone.utc) - timedelta(hours=CONTEXT_HOURS)).isoformat(timespec="seconds")
    done_key = lambda r: f"{r['id']}:{len(r['summary'])}"
    seen = set(json.loads(store.get_meta(con, "trimmed_stories", "[]")))
    rows = con.execute("SELECT id, headline, summary FROM stories WHERE updated >= ? ORDER BY updated DESC", (since,)).fetchall()
    todo = {r["id"]: r for r in rows if len(r["summary"].split()) > MAX_SUMMARY_WORDS and done_key(r) not in seen}
    if not todo:
        return 0
    picked = dict(list(todo.items())[:batch])
    lines = [f"{r['id']} | {r['headline']} | {r['summary']}" for r in picked.values()]
    out, cost = _llm_json(MODEL, AGY_MODELS, TRIM_SYSTEM, "STORIES (id | headline | summary):\n" + "\n".join(lines),
                          TRIM_SCHEMA, "Condense the summaries according to your instructions.", log=log)
    changed = 0
    for s in out["stories"]:
        r = picked.get(s.get("id"))
        new_sum = (s.get("summary") or "").strip()
        words = len(new_sum.split())
        if not r or words < 10 or words >= len(r["summary"].split()):
            continue
        con.execute("UPDATE stories SET summary=? WHERE id=?", (new_sum, r["id"]))
        seen.add(f"{r['id']}:{len(new_sum)}")
        changed += 1
    for r in picked.values():
        seen.add(done_key(r))
    store.set_meta(con, "trimmed_stories", json.dumps(sorted(seen)[-300:]))
    con.commit()
    log(f"trim: {len(picked)} wordy stories (> {MAX_SUMMARY_WORDS}w), {changed} condensed; cost ${cost or 0:.3f}")
    return changed


def _is_outage_error(err):
    """Auth, subscription, or quota errors shouldn't burn per-item attempts and drop news as broken."""
    msg = str(err).lower()
    return any(k in msg for k in (
        "subscription", "authentication required", "not signed in", "no subscription credentials",
        "billing", "past due", "hit your", "usage limit", "limit reached", "rate limit", "rate-limit",
        "quota", "resource_exhausted", "overloaded", "429", "503",
    ))


def _note_attempt(con, items):
    """Count a failed content attempt on these items; drop the ones that have failed MAX_ATTEMPTS times."""
    for it in items:
        if it["attempts"] + 1 >= MAX_ATTEMPTS:
            con.execute("UPDATE items SET status='cut', cut_category='אחר', cut_reason='נכשל בעריכה', processed_at=? WHERE url=?",
                        (store.now_iso(), it["url"]))
        else:
            con.execute("UPDATE items SET attempts=attempts+1 WHERE url=?", (it["url"],))
    con.commit()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    con = store.connect()
    run_once(con)
