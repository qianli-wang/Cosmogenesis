from __future__ import annotations

import json
import sys

from emergent.config import EmergentConfig, PiConfig
from emergent.pi_loop import PiCredentialPool, PiLoopDriver


FAKE_PI = r'''
import json
import os
import re
import sys
from pathlib import Path

args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
match = re.search(r'"result_file"\s*:\s*"((?:\\.|[^"])*)"', prompt)
result_path = Path(json.loads('"' + match.group(1) + '"'))
result_path.parent.mkdir(parents=True, exist_ok=True)
payload = {"status": "final", "content": "fake answer", "summary": "fake", "evidence": [{"source": "fixture"}], "conditions": [], "references": [], "gaps": []}
result_path.write_text(json.dumps(payload), encoding="utf-8")
capture = os.environ.get("FAKE_PI_CAPTURE")
if capture:
    agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
    models = json.loads((agent_dir / "models.json").read_text())
    settings = json.loads((agent_dir / "settings.json").read_text())
    Path(capture).write_text(json.dumps({"args": args, "models": models, "settings": settings}), encoding="utf-8")
compaction_usages = os.environ.get("FAKE_PI_COMPACTION_USAGES")
if compaction_usages:
    for usage in json.loads(compaction_usages):
        event = {"type": "emergent_compaction_usage", "usage": usage, "content": [{"type": "text", "text": "not an answer"}]}
        print(json.dumps(event), flush=True)
message = {"role": "assistant", "content": [{"type": "text", "text": json.dumps(payload)}], "usage": {"input": 100, "output": 50}}
print(json.dumps({"type": "session", "id": "fake-session"}), flush=True)
print(json.dumps({"type": "turn_end", "message": message}), flush=True)
print(json.dumps({"type": "agent_end", "messages": [message]}), flush=True)
'''


def make_driver(tmp_path, capture, **pi_overrides):
    script = tmp_path / "fake_pi.py"
    script.write_text(FAKE_PI, encoding="utf-8")
    config = EmergentConfig(q_cost_units=1000, activation_timeout_seconds=10)
    pi = PiConfig(
        binary=str(script),
        launcher=(sys.executable,),
        workspace=tmp_path,
        sessions_root=tmp_path / "pi",
        model="deepseek-flash",
        base_url="http://gateway.invalid/v1",
        **pi_overrides,
    )
    import os
    os.environ["FAKE_PI_CAPTURE"] = str(capture)
    return PiLoopDriver(config, pi, PiCredentialPool(["fake-key"]))


def activation(loop="interaction:L1", kind="normal", session=None):
    return {
        "run_id": "run-test",
        "loop": {"id": loop, "session_id": session},
        "kind": kind,
        "budget_limit": 1000,
    }


def context(fresh=False):
    return {
        "interaction_id": "interaction", "goal": "test goal", "constraints": [],
        "budget_limit": 1000, "spent": 0, "total_budget": 16000,
        "fresh_probe": fresh, "local_summary": "", "new_results": [], "start_result": None,
    }


def test_real_subprocess_contract_usage_and_result_file(tmp_path):
    capture = tmp_path / "capture.json"
    driver = make_driver(tmp_path, capture)
    result = driver.run(activation(), context())
    assert result.result.status == "final"
    assert result.result.content == "fake answer"
    assert result.session_id == "fake-session"
    assert result.usage.cost_units(driver.config) == 300
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    assert recorded["args"][-2] == "-p"
    assert "--thinking" in recorded["args"]
    assert "--temperature" not in recorded["args"]
    provider = recorded["models"]["providers"]["emergent"]
    assert provider["baseUrl"] == "http://gateway.invalid/v1"
    assert provider["apiKey"] == "fake-key"
    assert result.stdout_path.exists()
    assert "fake answer" in result.stdout_path.read_text(encoding="utf-8")


def test_probe_fresh_session_and_resume_session(tmp_path):
    capture = tmp_path / "capture.json"
    driver = make_driver(tmp_path, capture)
    probe = activation(loop="interaction:L2", kind="probe")
    driver.run(probe, context(fresh=True))
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    assert "--temperature" not in recorded["args"]
    assert "--session" not in recorded["args"]
    resumed = activation(session="fake-session")
    driver.run(resumed, context())
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    assert recorded["args"][recorded["args"].index("--session") + 1] == "fake-session"


def test_scoped_loop_ids_are_safe_paths_and_credentials_stick(tmp_path):
    driver = make_driver(tmp_path, tmp_path / "capture.json")
    driver.run(activation(loop="challenge/one:L2", kind="probe"), context(fresh=True))
    assert (tmp_path / "pi" / "interaction" / "challenge_one_L2").exists()
    pool = PiCredentialPool(["k1", "k2", "k3"])
    assert pool.for_loop("other:L2") == pool.for_loop("other:L2")
    assert pool.for_loop("other:L2") == "k2"


def test_compaction_extension_and_settings_are_explicitly_enabled(tmp_path):
    capture = tmp_path / "capture.json"
    driver = make_driver(
        tmp_path,
        capture,
        compaction_reserve_tokens=123,
        compaction_keep_recent_tokens=45,
    )
    driver.run(activation(), context())
    recorded = json.loads(capture.read_text(encoding="utf-8"))
    args = recorded["args"]
    assert "--no-extensions" in args
    assert args[args.index("-e") + 1].endswith("emergent_compaction.ts")
    assert recorded["settings"] == {
        "compaction": {"enabled": True, "reserveTokens": 123, "keepRecentTokens": 45},
    }


def test_compaction_usage_is_aggregated_without_replacing_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_PI_COMPACTION_USAGES", json.dumps([
        {"input": 7, "output": 3, "reasoning": 2, "cacheRead": 4, "cacheWrite": 1},
        {"input": 5, "output": 2},
    ]))
    driver = make_driver(tmp_path, tmp_path / "capture.json")
    result = driver.run(activation(), context())
    assert result.result.content == "fake answer"
    assert result.usage.input_tokens == 112
    assert result.usage.output_tokens == 55
    assert result.usage.reasoning_tokens == 2
    assert result.usage.cache_read_tokens == 4
    assert result.usage.cache_write_tokens == 1
    assert result.usage.cost_units(driver.config) == 342


def test_compaction_token_settings_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("EMERGENT_BASE_URL", "local")
    monkeypatch.setenv("EMERGENT_COMPACTION_RESERVE_TOKENS", "234")
    monkeypatch.setenv("EMERGENT_COMPACTION_KEEP_RECENT_TOKENS", "56")
    config = PiConfig.from_env(tmp_path, tmp_path / "records")
    assert config.compaction_reserve_tokens == 234
    assert config.compaction_keep_recent_tokens == 56
