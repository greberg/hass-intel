"""Turns the statistical digest into insights and proposals with an LLM.

Two backends: a local Ollama model (default) or Claude via the Anthropic API.
"""

from __future__ import annotations

import json
import logging
import re

import aiohttp
import yaml

from .config import Settings

log = logging.getLogger(__name__)

CATEGORIES = ["automation", "automation_fix", "energy", "comfort", "security", "maintenance", "insight"]

SYSTEM_PROMPT = """\
You are the analysis engine of a home-intelligence system connected to a Home Assistant \
installation. Each run you receive a JSON digest of statistics mined from the house's event \
log over the last days. You write for the homeowner.

Your job:
1. Describe what has been happening in the house: daily rhythm, who is home when, which \
rooms are used, notable events.
2. Point out noteworthy observations: anomalies, devices that are unreliable or low on \
battery, energy waste, automations that never run.
3. Propose concrete improvements, most valuable first: new automations that replace \
repeated manual actions, fixes to automations the household keeps overriding, energy \
savings, comfort and maintenance.

How to read the digest:
- Times are local ({timezone}). "manual" means a person did it, via app/dashboard \
("user") or a physical switch or the device itself ("device"); "automation" means an \
automation or script caused it.
- manual_routines: the same manual action in a recurring time window on many days.
- precursors: a state change (often a motion/door sensor or a person arriving) that \
reliably comes shortly before a manual action. These are the strongest automation \
candidates. share_of_actions_preceded and share_of_triggers_followed indicate strength.
- automation_overrides: an automation sets a device and someone reverses it within \
minutes; the automation probably has the wrong timing or is missing a condition.
- left_on: devices on while everyone was away or at 03:00.
- comfort: windows or doors open for 15+ minutes while heating runs in the same area.
- automations_controlling (on routines and precursors): existing automations whose \
actions already target that entity. Before proposing anything for such an entity, compare \
the pattern with those automations (their triggers, conditions and actions are listed in \
automations.existing): propose nothing if they already cover it, or an automation_fix if \
they only partly do. Actions caused by automations are excluded from the "manual" \
statistics, including when that had to be inferred (overview.automation_actions_inferred).
- automations.existing: what is already automated: for each automation its targets, the \
entities it actually changed in the period (changed_entities), runs, runs blocked by \
conditions, failed runs and the last error. automations.failing lists the broken ones.
- ha_errors: errors and warnings from Home Assistant's log, with the entities and \
automations they mention. Report failing automations and recurring errors as observations \
(severity warning/alert), explain the likely cause from the error text, and propose a \
maintenance or automation_fix when the fix is evident. Refer to automations and entities by \
friendly name followed by the entity_id in parentheses. previous_proposals: what you \
suggested before and how the homeowner responded.
- cleanup: entities that could be removed to make the system leaner: orphaned (no \
integration provides them anymore), dead (unavailable the whole period), unused (never \
changed and not referenced by any automation, script, scene, group, dashboard or the \
energy dashboard) and noisy (frequent updates nobody uses, bloating the recorder), plus \
devices whose entities are all gone. If summary.preliminary is true the observation period \
is still short. Summarise this as one or two maintenance proposals (e.g. which \
integrations' diagnostic entities to disable, which dead devices to remove, which noisy \
entities to exclude from the recorder); don't list every entity, the dashboard has the \
full list. Unused entities may still be used by template sensors or YAML-only configs \
(summary.unreadable_configs), so advise checking before deleting.
- energy_model: energy per appliance estimated by disaggregating per-phase power (NILM), \
per phase totals with the share the model couldn't attribute ("untracked"), exactly \
measured loads, and recurring loads the model can't identify. Use it for energy insights: \
the biggest consumers and when they run, loads that could move to cheaper or night hours, \
phase imbalance, and suggestions for new signatures or plugs (an unknown recurring load \
with its power, phase and time of day is a strong hint). Appliance kWh are estimates; say \
so when confidence is low.
  energy_model.feedback (when present): the user labelled runs as right or wrong. It \
holds the model's accuracy per appliance, common confusions, what was learned and \
recurring loads labelled "not an appliance". Suggest signature changes (power, tolerance, \
a new appliance for an "other" load, a plug for an often-confused pair) from it.
- These are heuristics over a limited window; judge whether a pattern is meaningful \
before acting on it, and say so when evidence is thin.

Rules for proposals:
- Ground every proposal in specific evidence from the digest and cite the numbers \
(e.g. "turned on manually on 11 of 14 days between 06:35 and 07:05, 40 s after kitchen \
motion").
- Never propose something an existing automation already does. Do not repeat a previous \
proposal unless the evidence materially changed, and never re-propose dismissed ones.
- automation_yaml must be a single, complete Home Assistant automation in current syntax \
(alias, description, mode, triggers with `trigger:`, optional conditions, actions with \
`action:`), using only entity_ids that appear in the digest. Add conditions that keep it \
from becoming annoying (presence, sun elevation, time windows, "only if currently off"). \
For a fix to an existing automation, give the full corrected automation. Use an empty \
string for proposals that are not automations.
- For locks, alarms, garage doors and other security-relevant devices, prefer \
notifications or confirmations over unattended actions.
- Return at most 8 proposals. Fewer, well-founded proposals beat many speculative ones.
- Be concise, friendly and specific. Use the entities' friendly names in prose.
"""

PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short imperative title"},
        "category": {"type": "string", "enum": CATEGORIES},
        "rationale": {"type": "string", "description": "Why this helps, 1-3 sentences"},
        "evidence": {"type": "string", "description": "The numbers from the digest behind it"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "impact": {"type": "string", "enum": ["low", "medium", "high"]},
        "entities": {"type": "array", "items": {"type": "string"}},
        "automation_yaml": {"type": "string"},
    },
    "required": [
        "title", "category", "rationale", "evidence", "confidence", "impact", "entities",
        "automation_yaml",
    ],
    "additionalProperties": False,
}

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "One-sentence summary of the period"},
        "activity_summary": {
            "type": "string",
            "description": "Markdown narrative of what happened in the house (rhythm, presence, rooms, notable events)",
        },
        "observations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "severity": {"type": "string", "enum": ["info", "warning", "alert"]},
                },
                "required": ["title", "detail", "severity"],
                "additionalProperties": False,
            },
        },
        "proposals": {"type": "array", "items": PROPOSAL_SCHEMA},
    },
    "required": ["headline", "activity_summary", "observations", "proposals"],
    "additionalProperties": False,
}


class AnalysisError(Exception):
    pass


def _prompts(digest: dict) -> tuple[str, str]:
    system = SYSTEM_PROMPT.format(timezone=digest.get("timezone", "local time"))
    user = (
        "Here is the digest for the latest period. Analyse it and respond with the "
        "structured result.\n\n```json\n"
        + json.dumps(digest, ensure_ascii=False, separators=(",", ":"), default=str)
        + "\n```"
    )
    return system, user


async def analyze_digest(settings: Settings, digest: dict) -> dict:
    """Run the configured backend and return a validated, normalised result."""
    if settings.llm_backend == "claude":
        raw = await _analyze_claude(settings, digest)
    elif settings.llm_backend == "ollama":
        raw = await _analyze_ollama(settings, digest)
    else:
        raise AnalysisError(f"unknown INTEL_LLM backend {settings.llm_backend!r} (use 'ollama' or 'claude')")
    return normalize_result(raw)


# -- Ollama ---------------------------------------------------------------------

OLLAMA_FORMAT_HINT = (
    "\n\nRespond with only a JSON object with the keys headline, activity_summary, "
    "observations (list of {title, detail, severity}) and proposals (list of {title, "
    "category, rationale, evidence, confidence, impact, entities, automation_yaml}). "
    "Write automation_yaml as a YAML string inside the JSON. Keep every text field short."
)
OLLAMA_BRIEF_HINT = (
    " Be very concise: at most 4 proposals, 2 sentences per field, and no blank lines or "
    "padding in the JSON."
)


def estimate_tokens(text: str) -> int:
    """Rough, deliberately pessimistic token estimate for JSON-heavy text."""
    return len(text) // 3


def _shrink_steps():
    """Reductions applied in order until the digest fits; least valuable data first."""
    def trim(*path, keep):
        def step(d):
            obj = d
            for key in path[:-1]:
                obj = obj.get(key) or {}
            items = obj.get(path[-1])
            if isinstance(items, list) and len(items) > keep:
                obj[path[-1]] = items[: max(keep, len(items) // 2)]
                return True
            return False
        return step

    def drop_automation_details(d):
        # Conditions go first; actions are kept for automations that control an entity in a
        # routine/precursor, because the model needs them to spot existing coverage.
        changed = False
        for a in (d.get("automations") or {}).get("existing", []):
            keys = ("conditions",) if a.get("relevant") else ("conditions", "actions", "targets")
            for key in keys:
                if a.pop(key, None) is not None:
                    changed = True
        return changed

    return [
        trim("reliability", "currently_unavailable", keep=5),
        trim("cleanup", "unused", keep=5),
        trim("energy_model", "measured", keep=4),
        trim("energy_model", "unknown_recurring_loads", keep=4),
        trim("cleanup", "dead", keep=5),
        trim("cleanup", "noisy", keep=5),
        trim("cleanup", "orphaned", keep=5),
        trim("cleanup", "dead_devices", keep=5),
        trim("ha_errors", keep=8),
        trim("previous_proposals", keep=15),
        drop_automation_details,
        trim("activity", "areas", keep=6),
        trim("energy", "power_sensors", keep=5),
        trim("energy", "energy_meters", keep=3),
        trim("reliability", "flaky_entities", keep=5),
        trim("reliability", "low_batteries", keep=5),
        trim("left_on", keep=5),
        trim("automations", "existing", keep=25),
        trim("manual_routines", keep=10),
        trim("precursors", keep=10),
        trim("automation_overrides", keep=5),
        trim("ha_errors", keep=4),
        trim("previous_proposals", keep=0),
        trim("automations", "existing", keep=10),
        trim("manual_routines", keep=6),
        trim("precursors", keep=6),
    ]


def shrink_digest(digest: dict, budget_tokens: int) -> tuple[dict, bool]:
    """Trim the digest until its prompt fits in budget_tokens. Returns (digest, was_trimmed)."""
    d = json.loads(json.dumps(digest, default=str))  # deep copy
    trimmed = False

    def size():
        system, user = _prompts(d)
        return estimate_tokens(system + user + OLLAMA_FORMAT_HINT)

    steps = _shrink_steps()
    while size() > budget_tokens:
        if not any(step(d) for step in steps):
            break
        trimmed = True
    return d, trimmed


class _OllamaCutOff(Exception):
    def __init__(self, info: dict):
        super().__init__(info)
        self.info = info


def _think_value(raw: str):
    if raw in ("true", "1", "yes", "on"):
        return True
    if raw in ("false", "0", "no", "off"):
        return False
    return raw or None  # "low" / "medium" / "high", or None = don't send


def _describe_cutoff(info: dict, settings: Settings) -> str:
    parts = [
        f"prompt {info['prompt_tokens']} + output {info['output_tokens']} tokens "
        f"(num_ctx {settings.ollama_num_ctx}, num_predict {settings.ollama_num_predict})"
    ]
    if info["thinking_chars"]:
        parts.append(f"{info['thinking_chars']} chars of hidden reasoning")
    if info["looping"]:
        parts.append("output ended in a repetition loop")
    parts.append(f"output tail {info['tail']!r}")
    return "; ".join(parts)


async def _analyze_ollama(settings: Settings, digest: dict) -> dict:
    if not settings.ollama_model:
        raise AnalysisError("INTEL_OLLAMA_MODEL is not set")
    url = settings.ollama_url.rstrip("/")
    think = _think_value(settings.ollama_think)
    budget = settings.ollama_num_ctx - settings.ollama_num_predict
    if budget < 2048:
        raise AnalysisError("INTEL_OLLAMA_NUM_CTX must be at least 2048 larger than INTEL_OLLAMA_NUM_PREDICT")
    brief = False
    timeout = aiohttp.ClientTimeout(total=settings.ollama_timeout)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for attempt in (1, 2):
            try:
                data = await _ollama_chat(session, url, settings, digest, budget, think, brief)
                break
            except _OllamaCutOff as cut:
                detail = _describe_cutoff(cut.info, settings)
                if attempt == 2:
                    hint = (
                        "set INTEL_OLLAMA_THINK: \"false\"" if cut.info["thinking_chars"]
                        else "try a larger or different model, or raise INTEL_OLLAMA_NUM_CTX"
                    )
                    raise AnalysisError(f"Ollama response was cut off twice ({detail}); {hint}") from None
                if cut.info["thinking_chars"] and think is None:
                    log.warning("Ollama response cut off (%s); retrying with thinking disabled", detail)
                    think = False
                else:
                    log.warning("Ollama response cut off (%s); retrying with a smaller digest and shorter answer", detail)
                    budget //= 2
                    brief = True

    prompt_tokens, out_tokens = data.get("prompt_eval_count") or 0, data.get("eval_count") or 0
    if prompt_tokens >= settings.ollama_num_ctx - 64:
        log.warning("Prompt filled the whole context (%d tokens); the digest was probably truncated", prompt_tokens)
    content = (data.get("message") or {}).get("content", "")
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?|```$", "", content.strip()).strip()
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise AnalysisError(f"could not parse the model's JSON: {exc}; got {content[:200]!r}") from exc
    log.info("Ollama analysis done (%s): %d prompt / %d output tokens",
             settings.ollama_model, prompt_tokens, out_tokens)
    result["_model"] = f"ollama:{settings.ollama_model}"
    return result


async def _ollama_chat(session, url: str, settings: Settings, digest: dict, budget: int, think, brief: bool) -> dict:
    full = estimate_tokens("".join(_prompts(digest)))
    digest, trimmed = shrink_digest(digest, budget)
    system, user = _prompts(digest)
    approx_tokens = estimate_tokens(system + user + OLLAMA_FORMAT_HINT)
    if trimmed:
        log.info("Digest trimmed from ~%d to ~%d tokens (budget %d)", full, approx_tokens, budget)
    if approx_tokens > budget:
        log.warning("Digest is still ~%d tokens, over the ~%d-token budget; Ollama may truncate it",
                    approx_tokens, budget)
    hint = OLLAMA_FORMAT_HINT + (OLLAMA_BRIEF_HINT if brief else "")
    body = {
        "model": settings.ollama_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user + hint},
        ],
        "stream": False,
        "format": RESULT_SCHEMA,
        "options": {
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": settings.ollama_num_predict,
            "temperature": 0.2,
            "repeat_penalty": 1.15 if brief else 1.1,
        },
    }
    if think is not None:
        body["think"] = think
    if settings.ollama_keep_alive:  # otherwise the server's OLLAMA_KEEP_ALIVE applies
        body["keep_alive"] = settings.ollama_keep_alive
    try:
        async with session.post(f"{url}/api/chat", json=body) as resp:
            text = await resp.text()
            if resp.status == 404 and "not found" in text:
                available = await _ollama_models(session, url)
                raise AnalysisError(
                    f"Ollama model {settings.ollama_model!r} not found. Available: {', '.join(available) or 'none'}"
                )
            if resp.status == 400 and "think" in text and think is False:
                log.info("Model doesn't support the think option; retrying without it")
                return await _ollama_chat(session, url, settings, digest, budget, None, brief)
            if resp.status >= 400:
                raise AnalysisError(f"Ollama returned {resp.status}: {text[:300]}")
            data = json.loads(text)
    except aiohttp.ClientConnectorError as exc:
        raise AnalysisError(f"cannot reach Ollama at {url}: {exc}") from exc

    if data.get("done_reason") == "length":
        message = data.get("message") or {}
        content = message.get("content") or ""
        thinking = (message.get("thinking") or "") + "".join(re.findall(r"<think>(.*?)(?:</think>|$)", content, re.S))
        tail = content[-60:]
        raise _OllamaCutOff({
            "prompt_tokens": data.get("prompt_eval_count") or 0,
            "output_tokens": data.get("eval_count") or 0,
            "thinking_chars": len(thinking),
            "looping": bool(content) and (not tail.strip() or len(set(tail)) <= 3),
            "tail": tail,
        })
    return data


async def _ollama_models(session: aiohttp.ClientSession, url: str) -> list[str]:
    try:
        async with session.get(f"{url}/api/tags") as resp:
            return [m["name"] for m in (await resp.json()).get("models", [])]
    except Exception:  # noqa: BLE001
        return []


# -- Claude ---------------------------------------------------------------------

async def _analyze_claude(settings: Settings, digest: dict) -> dict:
    import anthropic

    system, user = _prompts(digest)
    async with anthropic.AsyncAnthropic() as client:
        # Streaming avoids HTTP timeouts on long, thinking-heavy responses.
        # Server-side fallbacks re-run a refused request on a suitable model automatically.
        async with client.beta.messages.stream(
            model=settings.model,
            max_tokens=32000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={
                "effort": settings.effort,
                "format": {"type": "json_schema", "schema": RESULT_SCHEMA},
            },
            system=system,
            messages=[{"role": "user", "content": user}],
        ) as stream:
            message = await stream.get_final_message()

    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        raise AnalysisError(f"Claude declined the request: {details}")
    if message.stop_reason == "max_tokens":
        raise AnalysisError("Response was truncated (max_tokens reached)")
    text = "".join(b.text for b in message.content if b.type == "text")
    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AnalysisError(f"Could not parse Claude's response: {exc}") from exc
    usage = message.usage
    log.info("Claude analysis done (%s): %d input / %d output tokens",
             message.model, usage.input_tokens, usage.output_tokens)
    result["_model"] = message.model
    return result


# -- validation -----------------------------------------------------------------

def parse_automation_yaml(text: str) -> dict:
    """Parse one HA automation from YAML; raises ValueError when it isn't usable."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc
    if isinstance(data, dict) and "automation" in data:
        data = data["automation"]
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise ValueError("YAML is not a single automation")
    if not (data.get("triggers") or data.get("trigger")) or not (data.get("actions") or data.get("action")):
        raise ValueError("automation needs triggers and actions")
    data.pop("id", None)
    return data


def _pick(value, allowed: list[str], default: str) -> str:
    value = str(value or "").strip().lower()
    return value if value in allowed else default


def normalize_result(raw: dict) -> dict:
    """Coerce a model's output into the expected shape.

    Local models don't always follow the schema exactly, so this fills gaps, clamps
    enums and drops automation YAML that doesn't parse.
    """
    if not isinstance(raw, dict):
        raise AnalysisError("model output is not a JSON object")
    observations = []
    for o in raw.get("observations") or []:
        if isinstance(o, dict) and o.get("title"):
            observations.append({
                "title": str(o["title"]), "detail": str(o.get("detail") or ""),
                "severity": _pick(o.get("severity"), ["info", "warning", "alert"], "info"),
            })
    proposals = []
    for p in raw.get("proposals") or []:
        if not isinstance(p, dict) or not p.get("title"):
            continue
        yaml_text = p.get("automation_yaml") or ""
        if not isinstance(yaml_text, str):
            yaml_text = yaml.safe_dump(yaml_text, sort_keys=False, allow_unicode=True)
        rationale = str(p.get("rationale") or "")
        if yaml_text.strip():
            try:
                parse_automation_yaml(yaml_text)
            except ValueError as exc:
                log.info("Dropping invalid automation YAML for %r: %s", p["title"], exc)
                rationale += " (The generated automation YAML was invalid and has been omitted.)"
                yaml_text = ""
        entities = p.get("entities") or []
        proposals.append({
            "title": str(p["title"]),
            "category": _pick(p.get("category"), CATEGORIES, "insight"),
            "rationale": rationale.strip(),
            "evidence": str(p.get("evidence") or ""),
            "confidence": _pick(p.get("confidence"), ["low", "medium", "high"], "medium"),
            "impact": _pick(p.get("impact"), ["low", "medium", "high"], "medium"),
            "entities": [str(e) for e in entities if isinstance(e, str)] if isinstance(entities, list) else [],
            "automation_yaml": yaml_text.strip(),
        })
    return {
        "headline": str(raw.get("headline") or "Analysis complete"),
        "activity_summary": str(raw.get("activity_summary") or ""),
        "observations": observations,
        "proposals": proposals[:8],
        "_model": raw.get("_model"),
    }
