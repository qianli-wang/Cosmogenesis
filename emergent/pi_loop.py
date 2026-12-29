from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import EmergentConfig, PiConfig
from .context import ContextManager
from .models import LoopResult, Usage


class PiCredentialPool:
    def __init__(self, values: list[str] | None = None):
        if values is None:
            values = []
            pool = os.environ.get("EMERGENT_API_KEYS", "")
            values.extend(item.strip() for item in pool.split(",") if item.strip())
            value = os.environ.get("EMERGENT_API_KEY", "").strip()
            if value:
                values.append(value)
        self.values = list(dict.fromkeys(value.strip() for value in values if value.strip()))
        if not self.values:
            raise RuntimeError("model credentials must be supplied externally")

    def for_loop(self, loop_id: str) -> str:
        try:
            ordinal = int(loop_id.rsplit(":", 1)[-1].removeprefix("L"))
        except ValueError:
            ordinal = 1
        return self.values[(max(1, ordinal) - 1) % len(self.values)]


@dataclass(slots=True)
class PiRunResult:
    result: LoopResult
    usage: Usage
    session_id: str | None
    stdout_path: Path
    stderr_path: Path


@dataclass(slots=True)
class _RawPiResult:
    payload: dict[str, Any]
    usage: Usage
    session_id: str | None
    stdout_path: Path
    stderr_path: Path


class _StreamState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id: str | None = None
        self.turn_usages: list[Usage] = []
        self.fallback_usages: list[Usage] = []
        self.compaction_usages: list[Usage] = []
        self.response_text = ""
        self.seen_turn_usage = False

    def consume(self, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        with self.lock:
            if event.get("type") == "session" and isinstance(event.get("id"), str):
                self.session_id = event["id"]
            if event.get("type") == "emergent_compaction_usage":
                if isinstance(event.get("usage"), dict):
                    self.compaction_usages.append(Usage.from_dict(event["usage"]))
            elif event.get("type") == "turn_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role") == "assistant":
                    if isinstance(message.get("usage"), dict):
                        self.turn_usages.append(Usage.from_dict(message["usage"]))
                        self.seen_turn_usage = True
                    text = _message_text(message)
                    if text:
                        self.response_text = text
            elif event.get("type") == "agent_end":
                messages = event.get("messages")
                if isinstance(messages, list):
                    for message in reversed(messages):
                        if isinstance(message, dict) and message.get("role") == "assistant":
                            text = _message_text(message)
                            if text:
                                self.response_text = text
                            if isinstance(message.get("usage"), dict):
                                self.fallback_usages.append(Usage.from_dict(message["usage"]))
                            break

    def usage(self) -> Usage:
        with self.lock:
            usages = [*(self.turn_usages if self.seen_turn_usage else self.fallback_usages), *self.compaction_usages]
            return Usage(
                input_tokens=sum(item.input_tokens for item in usages),
                output_tokens=sum(item.output_tokens for item in usages),
                reasoning_tokens=sum(item.reasoning_tokens for item in usages),
                cache_read_tokens=sum(item.cache_read_tokens for item in usages),
                cache_write_tokens=sum(item.cache_write_tokens for item in usages),
                extra_cost_units=sum(item.extra_cost_units for item in usages),
            )


class PiLoopDriver:
    def __init__(
        self,
        config: EmergentConfig,
        pi_config: PiConfig,
        credentials: PiCredentialPool | None = None,
    ):
        self.config = config
        self.pi_config = pi_config
        self.credentials = credentials or PiCredentialPool()
        self.contexts = ContextManager(config)
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._process_lock = threading.Lock()
        self._cancelled = threading.Event()

    def run(
        self,
        activation: dict[str, Any],
        context: dict[str, Any],
        *,
        memories: list[dict[str, Any]] | None = None,
    ) -> PiRunResult:
        run_id = activation["run_id"]
        loop_id = activation["loop"]["id"]
        result_path = self.pi_config.sessions_root / "results" / f"{run_id}.json"
        prompt = self.contexts.build(context, result_path=str(result_path), memories=memories)
        raw = self._execute(
            prompt,
            run_id=run_id,
            loop_id=loop_id,
            interaction_id=context["interaction_id"],
            session_id=activation["loop"].get("session_id"),
            budget_limit=activation["budget_limit"],
            result_path=result_path,
        )
        return PiRunResult(
            result=LoopResult.from_dict(raw.payload, max_chars=self.config.max_result_chars),
            usage=raw.usage,
            session_id=raw.session_id,
            stdout_path=raw.stdout_path,
            stderr_path=raw.stderr_path,
        )

    def complete_json(self, prompt: str, *, label: str = "memory") -> dict[str, Any]:
        run_id = f"{label}-{time.time_ns()}"
        result_path = self.pi_config.sessions_root / "results" / f"{run_id}.json"
        raw = self._execute(
            prompt,
            run_id=run_id,
            loop_id="memory",
            interaction_id="_maintenance",
            session_id=None,
            budget_limit=self.config.q_cost_units,
            result_path=result_path,
            enable_tools=False,
        )
        return raw.payload

    def _execute(
        self,
        prompt: str,
        *,
        run_id: str,
        loop_id: str,
        interaction_id: str,
        session_id: str | None,
        budget_limit: int,
        result_path: Path,
        enable_tools: bool = True,
    ) -> _RawPiResult:
        if self._cancelled.is_set():
            raise RuntimeError("Pi driver is stopping")
        interaction_root = self.pi_config.sessions_root / _path_component(interaction_id) / _path_component(loop_id)
        agent_dir = interaction_root / "agent"
        sessions_dir = interaction_root / "sessions"
        logs_dir = self.pi_config.sessions_root / "logs"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        agent_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)
        models_path = agent_dir / "models.json"
        models_path.write_text(self._models_json(self.credentials.for_loop(loop_id)), encoding="utf-8")
        settings_path = agent_dir / "settings.json"
        settings_path.write_text(json.dumps({
            "compaction": {
                "enabled": True,
                "reserveTokens": self.pi_config.compaction_reserve_tokens,
                "keepRecentTokens": self.pi_config.compaction_keep_recent_tokens,
            },
        }, separators=(",", ":")), encoding="utf-8")
        try:
            models_path.chmod(0o600)
        except OSError:
            pass
        argv = [
            *self.pi_config.launcher,
            self.pi_config.binary,
            "--provider", self.pi_config.provider,
            "--model", self.pi_config.model,
            "--mode", "json",
            "--session-dir", str(sessions_dir),
            "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes", "--no-context-files",
            "-e", str(Path(__file__).resolve().parent / "pi" / "emergent_compaction.ts"),
        ]
        if enable_tools:
            argv.extend(["--tools", "read,write,edit,bash,grep,find,ls"])
        else:
            argv.append("--no-tools")
        if self.pi_config.thinking and self.pi_config.thinking.lower() != "off":
            argv.extend(["--thinking", self.pi_config.thinking])
        if session_id:
            argv.extend(["--session", session_id])
        argv.extend(["-p", prompt])
        env = dict(os.environ)
        env["PI_CODING_AGENT_DIR"] = str(agent_dir)
        env["NODE_OPTIONS"] = os.environ.get("NODE_OPTIONS", "--max-old-space-size=512")
        stdout_path = logs_dir / f"{run_id}.stdout.jsonl"
        stderr_path = logs_dir / f"{run_id}.stderr.log"
        state = _StreamState()
        process = subprocess.Popen(
            argv,
            cwd=str(self.pi_config.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=os.name != "nt",
            bufsize=1,
        )
        with self._process_lock:
            self._processes[run_id] = process
        budget_exceeded = threading.Event()

        def on_stdout(line: str) -> None:
            state.consume(line)
            if state.usage().cost_units(self.config) > budget_limit and not budget_exceeded.is_set():
                budget_exceeded.set()
                threading.Thread(target=self._terminate, args=(process,), daemon=True).start()

        with stdout_path.open("w", encoding="utf-8") as stdout_file, stderr_path.open("w", encoding="utf-8") as stderr_file:
            stdout_thread = threading.Thread(target=self._drain, args=(process.stdout, stdout_file, on_stdout), daemon=True)
            stderr_thread = threading.Thread(target=self._drain, args=(process.stderr, stderr_file, None), daemon=True)
            stdout_thread.start()
            stderr_thread.start()
            timed_out = False
            try:
                process.wait(timeout=self.config.activation_timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._terminate(process)
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)
        with self._process_lock:
            self._processes.pop(run_id, None)
        session_id = state.session_id or session_id
        usage = state.usage()
        payload: dict[str, Any] | None = None
        if result_path.exists():
            try:
                payload = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
        if payload is None:
            payload = _extract_json(state.response_text)
        if payload is None:
            reason = "activation timeout" if timed_out else "cost budget exhausted" if budget_exceeded.is_set() else "no structured result"
            raise RuntimeError(f"Pi run failed ({reason}, rc={process.returncode}); logs={stdout_path}")
        return _RawPiResult(payload, usage, session_id, stdout_path, stderr_path)

    def cancel_all(self) -> None:
        self._cancelled.set()
        with self._process_lock:
            processes = list(self._processes.values())
        for process in processes:
            self._terminate(process)

    def release_loop(self, interaction_id: str, loop_id: str) -> None:
        import shutil
        path = self.pi_config.sessions_root / _path_component(interaction_id) / _path_component(loop_id)
        shutil.rmtree(path, ignore_errors=True)

    def release_interaction(self, interaction_id: str) -> None:
        import shutil
        shutil.rmtree(self.pi_config.sessions_root / _path_component(interaction_id), ignore_errors=True)

    def _models_json(self, api_key: str) -> str:
        model = {
            "id": self.pi_config.model,
            "name": self.pi_config.model,
            "contextWindow": self.pi_config.context_window,
            "maxTokens": 8192,
            "reasoning": self.pi_config.thinking.lower() != "off",
        }
        provider = {
            "baseUrl": self.pi_config.base_url,
            "api": self.pi_config.provider_api,
            "apiKey": api_key,
            "models": [model],
        }
        return json.dumps({"providers": {self.pi_config.provider: provider}}, separators=(",", ":"))

    @staticmethod
    def _drain(pipe: Any, output: Any, callback: Callable[[str], None] | None) -> None:
        try:
            for line in iter(pipe.readline, ""):
                output.write(line)
                output.flush()
                if callback:
                    callback(line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    @staticmethod
    def _signal(process: subprocess.Popen[str], sig: signal.Signals) -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "nt" or not hasattr(os, "killpg"):
                process.send_signal(sig)
            else:
                os.killpg(os.getpgid(process.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    @classmethod
    def _terminate(cls, process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        cls._signal(process, signal.SIGTERM)
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        cls._signal(process, signal.SIGKILL)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    return "\n".join(
        item.get("text", "") for item in content
        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
    ).strip()


def _path_component(value: str) -> str:
    return "".join(char if char.isalnum() or char in {"-", "_", "."} else "_" for char in value)


def _extract_json(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None
