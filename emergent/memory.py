from __future__ import annotations

import json
from typing import Any

from .pi_loop import PiLoopDriver
from .store import EmergentStore

MEMORY_PROMPT = """你是长期记忆整合器，只处理下面这次交互中尚未整合的新增事件。
不要复述操作流水，不保存一次性 URL、数值或题目答案；只提炼未来可复用的方法、成立条件、失败适用边界和更正。
已有记忆以 ID 列出。若新证据否定旧知识，用 correct，并引用 target_memory_id；不要改写或删除历史。
只输出一个 JSON 对象：{"actions": [
  {"action":"add", "statement":"可复用知识", "conditions":["成立条件"], "scope":"global"},
  {"action":"reinforce", "target_memory_id":"memory_..."},
  {"action":"correct", "target_memory_id":"memory_...", "statement":"修正后的知识", "conditions":["新条件"], "scope":"global"},
  {"action":"retire", "target_memory_id":"memory_..."}
]}。
没有值得长期保留的内容就输出 {"actions": []}。不要编造记录中不存在的经验。"""


class MemoryConsolidator:
    def __init__(self, store: EmergentStore, driver: PiLoopDriver):
        self.store = store
        self.driver = driver

    def consolidate(self, interaction_id: str) -> int:
        interaction = self.store.interaction(interaction_id)
        cursor = interaction["memory_cursor"]
        events = self.store.events(interaction_id, after_seq=cursor)
        if not events:
            return cursor
        existing = self.store.memories()
        batches: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        size = 0
        for event in events:
            encoded_size = len(json.dumps(event, ensure_ascii=False))
            if current and (len(current) >= 100 or size + encoded_size > self.store.config.max_context_chars // 2):
                batches.append(current)
                current, size = [], 0
            current.append(event)
            size += encoded_size
        if current:
            batches.append(current)
        processed = cursor
        for batch in batches:
            prompt = MEMORY_PROMPT + "\n\n已有记忆：\n" + json.dumps(existing, ensure_ascii=False)
            prompt += "\n\n新增事件：\n" + json.dumps(batch, ensure_ascii=False)
            payload = self.driver.complete_json(prompt)
            actions = payload.get("actions")
            if not isinstance(actions, list) or not all(isinstance(item, dict) for item in actions):
                raise ValueError("memory consolidator must return an actions array")
            processed = self.store.consolidate_memory(interaction_id, actions)
            existing = self.store.memories()
        return processed
