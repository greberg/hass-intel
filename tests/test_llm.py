import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from hass_intel.config import Settings
from hass_intel.llm import AnalysisError, analyze_digest, normalize_result

GOOD_YAML = (
    "alias: Lamp follows TV\ntriggers:\n  - trigger: state\n    entity_id: media_player.tv\n    to: playing\n"
    "actions:\n  - action: light.turn_on\n    target:\n      entity_id: light.lamp\n"
)


def fake_ollama(reply: dict, seen: list):
    async def chat(request):
        body = await request.json()
        seen.append(body)
        if body["model"] != "qwen3:14b":
            return web.json_response({"error": f"model '{body['model']}' not found"}, status=404)
        content = "<think>hmm</think>" + json.dumps(reply)
        return web.json_response({
            "message": {"role": "assistant", "content": content},
            "done_reason": "stop", "prompt_eval_count": 1200, "eval_count": 300,
        })

    async def tags(request):
        return web.json_response({"models": [{"name": "qwen3:14b"}, {"name": "llama3.1:8b"}]})

    app = web.Application()
    app.add_routes([web.post("/api/chat", chat), web.get("/api/tags", tags)])
    return app


def run_with(reply, model="qwen3:14b"):
    seen = []

    async def go():
        server = TestServer(fake_ollama(reply, seen))
        await server.start_server()
        try:
            settings = Settings(ollama_url=str(server.make_url("")), ollama_model=model, ollama_num_ctx=8192)
            return await analyze_digest(settings, {"timezone": "Europe/Stockholm", "overview": {}})
        finally:
            await server.close()

    return asyncio.run(go()), seen


def test_ollama_request_and_result():
    reply = {
        "headline": "Quiet week", "activity_summary": "Mostly evenings.",
        "observations": [{"title": "Battery low", "detail": "12%", "severity": "warning"}],
        "proposals": [{
            "title": "Lamp follows TV", "category": "automation", "rationale": "Habit", "evidence": "14/14",
            "confidence": "high", "impact": "medium", "entities": ["light.lamp"], "automation_yaml": GOOD_YAML,
        }],
    }
    result, seen = run_with(reply)
    body = seen[0]
    assert body["stream"] is False and body["format"]["type"] == "object"
    assert body["options"]["num_ctx"] == 8192
    assert body["messages"][0]["role"] == "system"
    assert result["headline"] == "Quiet week"
    assert result["proposals"][0]["automation_yaml"].startswith("alias: Lamp follows TV")
    assert result["_model"] == "ollama:qwen3:14b"


def test_ollama_missing_model_lists_available():
    with pytest.raises(AnalysisError, match="llama3.1:8b"):
        run_with({}, model="nope:1b")


def test_normalize_repairs_sloppy_output():
    out = normalize_result({
        "observations": [{"title": "X", "severity": "CRITICAL"}, "junk"],
        "proposals": [
            {"title": "Bad yaml", "category": "Automation", "confidence": "very high",
             "automation_yaml": "alias: x\n  : broken: ["},
            {"title": "Dict yaml", "category": "nonsense", "entities": "light.a",
             "automation_yaml": {"alias": "y", "triggers": [{"trigger": "time", "at": "07:00"}],
                                 "actions": [{"action": "light.turn_on"}]}},
            {"no_title": True},
        ],
    })
    assert out["headline"] == "Analysis complete"
    assert out["observations"] == [{"title": "X", "detail": "", "severity": "info"}]
    bad, dict_yaml = out["proposals"]
    assert bad["automation_yaml"] == "" and "invalid" in bad["rationale"]
    assert bad["category"] == "automation" and bad["confidence"] == "medium"
    assert dict_yaml["category"] == "insight" and dict_yaml["entities"] == []
    assert "alias: y" in dict_yaml["automation_yaml"]


def test_keep_alive_left_to_server_by_default():
    _, seen = run_with({"headline": "x", "activity_summary": "", "observations": [], "proposals": []})
    assert "keep_alive" not in seen[0]


def test_shrink_digest_fits_budget():
    from hass_intel.llm import _prompts, estimate_tokens, shrink_digest

    big = {
        "timezone": "Europe/Stockholm",
        "overview": {"state_changes": 9999},
        "manual_routines": [{"entity_id": f"light.l{i}", "name": "Some light " * 3} for i in range(25)],
        "precursors": [{"trigger": f"binary_sensor.m{i}", "action": f"light.l{i}"} for i in range(25)],
        "automations": {"existing": [
            {"entity_id": f"automation.a{i}", "name": f"Auto {i}", "triggers": "x" * 200,
             "conditions": "y" * 300, "actions": "z" * 300} for i in range(120)
        ]},
        "previous_proposals": [{"title": f"Proposal {i}", "status": "dismissed"} for i in range(60)],
    }
    full = estimate_tokens("".join(_prompts(big)))
    small, trimmed = shrink_digest(big, 4000)
    assert trimmed and full > 4000
    assert estimate_tokens("".join(_prompts(small))) <= 4000
    # most valuable data survives longest
    assert len(small["manual_routines"]) >= 6 and len(small["precursors"]) >= 6
    assert "conditions" not in small["automations"]["existing"][0]
    assert len(big["automations"]["existing"]) == 120  # original untouched
    untouched, trimmed = shrink_digest(big, 10**6)
    assert not trimmed and untouched == json.loads(json.dumps(big))


OK_REPLY = {"headline": "ok", "activity_summary": "", "observations": [], "proposals": []}


def run_sequence(responses, **settings_kw):
    """Fake Ollama that returns the given (status, json) responses in order."""
    seen = []

    async def chat(request):
        seen.append(await request.json())
        status, payload = responses[min(len(seen), len(responses)) - 1]
        return web.json_response(payload, status=status)

    async def go():
        app = web.Application()
        app.add_routes([web.post("/api/chat", chat)])
        server = TestServer(app)
        await server.start_server()
        try:
            settings = Settings(ollama_url=str(server.make_url("")), ollama_model="m", **settings_kw)
            return await analyze_digest(settings, {"timezone": "UTC", "overview": {}})
        finally:
            await server.close()

    return asyncio.run(go()), seen


def _cut(content="", thinking=""):
    return 200, {"message": {"content": content, "thinking": thinking}, "done_reason": "length",
                 "prompt_eval_count": 9000, "eval_count": 6144}


def _ok():
    return 200, {"message": {"content": json.dumps(OK_REPLY)}, "done_reason": "stop"}


def test_thinking_cutoff_retries_without_thinking():
    result, seen = run_sequence([_cut(thinking="let me think " * 500), _ok()])
    assert result["headline"] == "ok"
    assert "think" not in seen[0] and seen[1]["think"] is False
    assert seen[0]["options"]["num_predict"] == 6144


def test_loop_cutoff_retries_smaller_then_reports():
    with pytest.raises(AnalysisError, match="cut off twice.*repetition loop"):
        run_sequence([_cut(content='{"headline": "x"' + "\n" * 200)])


def test_loop_cutoff_second_attempt_is_brief():
    result, seen = run_sequence([_cut(content='{"a":' + " " * 100), _ok()])
    assert result["headline"] == "ok"
    assert "at most 4 proposals" in seen[1]["messages"][1]["content"]
    assert seen[1]["options"]["repeat_penalty"] > seen[0]["options"]["repeat_penalty"]


def test_think_option_rejected_falls_back():
    result, seen = run_sequence(
        [(400, {"error": "\"m\" does not support thinking"}), _ok()], ollama_think="false"
    )
    assert result["headline"] == "ok"
    assert seen[0]["think"] is False and "think" not in seen[1]
