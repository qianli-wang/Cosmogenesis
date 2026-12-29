from __future__ import annotations

import json
from typing import Any

from .config import EmergentConfig

COMMON_INSTRUCTION = (
    "根据眼前材料直接推进用户的原目标。能完整回答就交付，否则留下已经得到的具体结果及其依据。"
    "无需提出人员安排或分工建议。"
)

RESULT_CONTRACT = """
本次结束时只提交一个 JSON 对象，不要使用 Markdown 代码围栏：
{
  "status": "partial | final | stopped | waiting",
  "content": "具体成果；final 时是对用户原目标的完整回答",
  "summary": "供后续激活使用的简短局部摘要",
  "judgment_key": "这份成果所判断问题的稳定短标识，默认 root",
  "depends_on": [{"material_id": "实际依据的材料 ID", "version": "实际阅读的版本"}],
  "evidence": [{"source": "文件/命令/资料", "locator": "位置", "note": "依据"}],
  "conditions": ["成果成立的条件"],
  "references": ["实际采用并促成了本新版本的成果 ID"],
  "gaps": ["仍未解决的缺口；final 中如有限制必须同时在 content 里说明"],
  "missing": [{"gap_id": "稳定缺口 ID", "description": "缺少的具体依据"}],
  "workpaper": {"id": "底稿 ID", "content": "可复核中间成果", "total_units": 7,
    "remaining_units": 1, "review_units": 1, "valid_units": 7,
    "depends_on": [], "shared": false, "separable": true},
  "related_results": ["本次同时得到的其他独立判断，每项使用同样的 partial 成果字段"],
  "wait": {"event_kinds": ["仅在 waiting 时需要的外部事件类型"], "source": "可选来源"}
}
partial 必须有新的具体结果；没有结果用 stopped；等待外部变化用 waiting。完整回答用 final。
只有真实中间底稿才填写 workpaper，工作量必须可核对；信息已全在共享成果里时 shared=true。
references 只填真正用于产生新内容的 ID，提及、赞同、复述或自我引用不算采用。采用不会自动恢复作者。
不得编造引用、证据、材料版本或成果。答案依赖失效证据时不要提交 final。不要建议创建 Agent 或分配角色。
""".strip()


class ContextManager:
    def __init__(self, config: EmergentConfig):
        self.config = config

    def build(
        self,
        context: dict[str, Any],
        *,
        result_path: str,
        memories: list[dict[str, Any]] | None = None,
    ) -> str:
        fixed = {
            "goal": context["goal"],
            "constraints": context["constraints"],
            "budget_limit_cost_units": context["budget_limit"],
            "spent_cost_units": context["spent"],
            "total_budget_cost_units": context["total_budget"],
        }
        optional: dict[str, Any] = {"judgment_key": context.get("judgment_key", "root")}
        if context["fresh_probe"]:
            optional["independent_attempt"] = "只依据原始输入和允许披露的材料独立推进；首次提交前没有其他路线的信息。"
            optional["materials"] = context.get("materials") or []
        else:
            optional["local_summary"] = context.get("local_summary") or ""
            optional["start_result"] = context.get("start_result")
            optional["new_results"] = context.get("new_results") or []
            optional["memories"] = memories or []
            optional["workpaper"] = context.get("workpaper")
        if context.get("review_id"):
            optional["review_id"] = context["review_id"]
        optional["result_file"] = result_path
        prompt = (
            "# 通用指令\n" + COMMON_INSTRUCTION + "\n\n"
            "# 原始目标与不可省略约束\n" + self._json(fixed) + "\n\n"
            "# 当前上下文\n" + self._json(optional) + "\n\n"
            "# 输出合同\n" + RESULT_CONTRACT + "\n"
            "优先把同一 JSON 原子写入 result_file，再在最终消息中原样输出。"
        )
        if len(prompt) <= self.config.max_context_chars:
            return prompt
        optional = self._shrink(optional, len(prompt) - self.config.max_context_chars)
        prompt = (
            "# 通用指令\n" + COMMON_INSTRUCTION + "\n\n"
            "# 原始目标与不可省略约束\n" + self._json(fixed) + "\n\n"
            "# 当前上下文（有界）\n" + self._json(optional) + "\n\n"
            "# 输出合同\n" + RESULT_CONTRACT + "\n"
            "优先把同一 JSON 原子写入 result_file，再在最终消息中原样输出。"
        )
        if len(prompt) > self.config.max_context_chars:
            raise ValueError("original goal and constraints exceed EMERGENT_MAX_CONTEXT_CHARS")
        return prompt

    def _shrink(self, optional: dict[str, Any], excess: int) -> dict[str, Any]:
        result = dict(optional)
        for key in ("memories", "new_results"):
            items = list(result.get(key) or [])
            while items and excess > 0:
                removed = items.pop()
                excess -= len(self._json(removed)) // 2 + 1
            if items != result.get(key):
                omitted = len(result.get(key) or []) - len(items)
                result[key] = items
                result[f"{key}_omitted"] = omitted
        for key in ("local_summary",):
            value = result.get(key)
            if isinstance(value, str) and excess > 0 and value:
                keep = max(0, len(value) - excess - 200)
                result[key] = value[:keep]
                if keep < len(value):
                    result[key + "_truncated"] = True
                excess = max(0, excess - (len(value) - keep))
        return result

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
