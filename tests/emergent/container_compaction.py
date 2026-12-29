from __future__ import annotations

import json
import os
import shutil
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from emergent.config import EmergentConfig, PiConfig
from emergent.pi_loop import PiCredentialPool, PiLoopDriver

ROOT = Path("/tmp/emergent-container-compaction")
shutil.rmtree(ROOT, ignore_errors=True)
ROOT.mkdir(parents=True)
STATE = {"normal": 0, "compactions": 0}
LOCK = threading.Lock()
SUMMARY = """## Original Goal
Preserve the original objective and artifact ART-001.
## Non-negotiable Constraints
- CON-17 remains binding.
## Valid Evidence and Sources
- Evidence E-01 from first activation.
## Unresolved Contradictions
- None known.
## Invalidated Information
- [INVALID] Old route was superseded by the current route.
## Local Progress
- Partial result PART-01 remains available.
## Artifact IDs and References
- ART-001, PART-01, E-01.
## Next Steps
1. Continue from the summarized state.
## File Read/Write Inventory
- Read: /tmp/input.txt
- Written/Modified: /tmp/output.txt
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        assert self.headers.get("Authorization") == "Bearer fake-model-key"
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        is_compaction = "EMERGENT V5 STRUCTURED COMPACTION" in str(request.get("messages", []))
        with LOCK:
            STATE["compactions" if is_compaction else "normal"] += 1
            normal_call = STATE["normal"]
        if is_compaction:
            content = SUMMARY
            usage = {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340}
        else:
            content = json.dumps({
                "status": "final",
                "content": f"normal answer {normal_call}",
                "summary": "container compaction fixture",
                "evidence": [{"source": "E-01"}],
                "conditions": [],
                "references": ["ART-001"],
                "gaps": [],
            })
            usage = (
                {"prompt_tokens": 1100, "completion_tokens": 20, "total_tokens": 1120}
                if normal_call == 1
                else {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
            )
        chunks = [
            {"id": "chat-compaction", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-flash",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]},
            {"id": "chat-compaction", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-flash",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"id": "chat-compaction", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-flash",
             "choices": [], "usage": usage},
        ]
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(("127.0.0.1", 18791), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
os.environ.update({"PI_OFFLINE": "1", "PI_TELEMETRY": "0"})
config = EmergentConfig(q_cost_units=100_000, total_budget_units=1_000_000, activation_timeout_seconds=60)
pi = PiConfig(
    base_url="http://127.0.0.1:18791/v1",
    thinking="off",
    context_window=1200,
    compaction_reserve_tokens=100,
    compaction_keep_recent_tokens=100,
    workspace=ROOT,
    sessions_root=ROOT / "pi",
)
driver = PiLoopDriver(config, pi, PiCredentialPool(["fake-model-key"]))
base_context = {
    "interaction_id": "compaction",
    "goal": "Original objective: retain ART-001 and evidence E-01. " + "padding " * 1000,
    "constraints": ["CON-17 remains binding"],
    "budget_limit": 100_000,
    "spent": 0,
    "total_budget": 1_000_000,
    "fresh_probe": False,
    "local_summary": "Partial result PART-01",
    "new_results": [],
    "start_result": None,
}
try:
    first = driver.run(
        {"run_id": "compaction-1", "loop": {"id": "compaction:L1", "session_id": None}, "budget_limit": 100_000},
        base_context,
    )
    assert first.session_id
    second = driver.run(
        {"run_id": "compaction-2", "loop": {"id": "compaction:L1", "session_id": first.session_id}, "budget_limit": 100_000},
        base_context,
    )
finally:
    driver.cancel_all()
    server.shutdown()

assert STATE["compactions"] >= 1, STATE
assert STATE["normal"] == 2, STATE
usage_events = []
for result in (first, second):
    for line in result.stdout_path.read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") == "emergent_compaction_usage":
            usage_events.append(event["usage"])
assert len(usage_events) == STATE["compactions"], (usage_events, STATE)
assert sum(item["input"] for item in usage_events) == 300 * STATE["compactions"]
compacted_usage = first.usage if first.usage.input_tokens >= 1400 else second.usage
assert compacted_usage.input_tokens >= 400
assert compacted_usage.output_tokens >= 50
session_dir = ROOT / "pi" / "compaction" / "compaction_L1" / "sessions"
entries = [
    json.loads(line)
    for path in session_dir.glob("*.jsonl")
    for line in path.read_text(encoding="utf-8").splitlines()
]
compactions = [entry for entry in entries if entry.get("type") == "compaction" and entry.get("fromHook")]
assert compactions, entries
assert SUMMARY.strip() in compactions[-1]["summary"]
assert "fake-model-key" not in first.stdout_path.read_text(encoding="utf-8")
assert "fake-model-key" not in second.stdout_path.read_text(encoding="utf-8")
print(json.dumps({
    "status": "PASS",
    "normal_calls": STATE["normal"],
    "compactions": STATE["compactions"],
    "usage_events": usage_events,
    "first_usage": asdict(first.usage),
    "second_usage": asdict(second.usage),
}))
