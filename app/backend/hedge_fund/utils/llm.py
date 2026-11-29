"""LLM 呼叫（取代上游以 LangChain 多供應商 `get_model` 為主的版本）。

保留上游的 `call_llm(prompt, pydantic_model, agent_name, state, max_retries, default_factory)`
介面，21 支 agent 不需修改。差異：

- **只走 OpenAI**，模型由 RunContext 決定（API 層已過白名單，見 api/hedge_fund.py），
  因為本專案的計費表 `module/token_usage.TOKEN_COST_TABLE` 只認得這些模型。
  上游的 langchain-anthropic / groq / ollama… 在本專案的 langchain 0.1.x 下也裝不起來。
- 用 OpenAI SDK 的 JSON mode，再以 pydantic 驗證；失敗重試，全部失敗就回 default_factory
  （與上游相同的降級策略）。
- 每次回應的 usage 累加到 RunContext，由 API 層入帳到 token_usage_logs。
- 取消旗標：每次呼叫前檢查，使用者斷線後不再花 token。
- 輸出語言：free-text 欄位（reasoning）要求以繁體中文撰寫，JSON key 與列舉值維持英文，
  前端與 portfolio manager 才解析得了。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from app.backend.hedge_fund.utils.progress import RunCancelled, current_run, progress

_DEFAULT_MODEL = "gpt-5.6-luna"
_LLM_TIMEOUT_SECONDS = float(os.getenv("HEDGE_FUND_LLM_TIMEOUT_SECONDS", "90"))

_client = None


def _get_client():
    """延遲建立同步 OpenAI client（thread-safe，可在多個 agent thread 共用）。"""
    global _client
    if _client is None:
        from openai import OpenAI

        _client = OpenAI(timeout=_LLM_TIMEOUT_SECONDS, max_retries=1)
    return _client


_ROLE_MAP = {"system": "system", "human": "user", "user": "user", "ai": "assistant", "assistant": "assistant"}


def _to_openai_messages(prompt: Any) -> List[Dict[str, str]]:
    """ChatPromptValue / BaseMessage 串列 / 純字串 → OpenAI messages。"""
    if hasattr(prompt, "to_messages"):
        prompt = prompt.to_messages()
    if isinstance(prompt, str):
        return [{"role": "user", "content": prompt}]
    messages: List[Dict[str, str]] = []
    for msg in prompt:
        if isinstance(msg, dict):
            messages.append({"role": msg.get("role", "user"), "content": str(msg.get("content", ""))})
            continue
        role = _ROLE_MAP.get(getattr(msg, "type", "human"), "user")
        content = msg.content if isinstance(msg.content, str) else json.dumps(msg.content, ensure_ascii=False)
        messages.append({"role": role, "content": content})
    return messages


def _format_instructions(pydantic_model: type[BaseModel], language: str) -> str:
    schema = json.dumps(pydantic_model.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
    lines = [
        "Respond with a single JSON object that conforms to this JSON schema:",
        schema,
        "Keep JSON keys and enum values (e.g. bullish/bearish/neutral, buy/sell/short/cover/hold) exactly as specified, in English.",
    ]
    if language and language.lower().startswith("zh"):
        lines.append("Write every free-text value (such as `reasoning`) in Traditional Chinese (zh-TW, 台灣用語).")
    return "\n".join(lines)


def _completion_kwargs(model: str, effort: str) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {"response_format": {"type": "json_object"}}
    if effort:
        kwargs["reasoning_effort"] = effort
    return kwargs


def call_llm(
    prompt: Any,
    pydantic_model: type[BaseModel],
    agent_name: Optional[str] = None,
    state: Any = None,
    max_retries: int = 3,
    default_factory=None,
) -> BaseModel:
    ctx = current_run()
    model = ctx.model if ctx else os.getenv("HEDGE_FUND_MODEL", _DEFAULT_MODEL)
    effort = ctx.reasoning_effort if ctx else ""
    language = ctx.output_language if ctx else "zh-TW"

    messages = _to_openai_messages(prompt)
    messages.append({"role": "system", "content": _format_instructions(pydantic_model, language)})

    for attempt in range(max_retries):
        if ctx:
            ctx.check_cancelled()
        try:
            resp = _get_client().chat.completions.create(
                model=model,
                messages=messages,
                **_completion_kwargs(model, effort),
            )
            usage = getattr(resp, "usage", None)
            if ctx and usage is not None:
                ctx.add_usage(model, usage.prompt_tokens or 0, usage.completion_tokens or 0)

            content = resp.choices[0].message.content or ""
            data = _parse_json(content)
            if data is None:
                raise ValueError("LLM 回應不是有效的 JSON")
            return pydantic_model.model_validate(data)
        except RunCancelled:
            raise
        except Exception as e:
            if agent_name:
                progress.update_status(agent_name, None, f"Error - retry {attempt + 1}/{max_retries}")
            if attempt == max_retries - 1:
                print(f"[HEDGE_FUND] LLM call failed after {max_retries} attempts ({agent_name}): {type(e).__name__}: {e}")
                if default_factory:
                    return default_factory()
                return create_default_response(pydantic_model)

    return create_default_response(pydantic_model)


def _parse_json(content: str) -> Optional[dict]:
    try:
        return json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return extract_json_from_response(content)


def create_default_response(model_class: type[BaseModel]) -> BaseModel:
    """Creates a safe default response based on the model's fields.（上游原樣）"""
    default_values = {}
    for field_name, field in model_class.model_fields.items():
        if field.annotation == str:
            default_values[field_name] = "Error in analysis, using default"
        elif field.annotation == float:
            default_values[field_name] = 0.0
        elif field.annotation == int:
            default_values[field_name] = 0
        elif hasattr(field.annotation, "__origin__") and field.annotation.__origin__ == dict:
            default_values[field_name] = {}
        else:
            if hasattr(field.annotation, "__args__"):
                default_values[field_name] = field.annotation.__args__[0]
            else:
                default_values[field_name] = None

    return model_class(**default_values)


def extract_json_from_response(content: str) -> Optional[dict]:
    """從 ```json 區塊或第一個 {...} 擷取 JSON。"""
    try:
        json_start = content.find("```json")
        if json_start != -1:
            json_text = content[json_start + 7 :]
            json_end = json_text.find("```")
            if json_end != -1:
                return json.loads(json_text[:json_end].strip())
        first, last = content.find("{"), content.rfind("}")
        if first != -1 and last > first:
            return json.loads(content[first : last + 1])
    except Exception:
        pass
    return None
