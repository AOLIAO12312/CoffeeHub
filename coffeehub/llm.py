"""DeepSeek（OpenAI 兼容）客户端：自然语言解析与面向店长的解释生成。"""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from openai import OpenAI

from . import config


class LLMError(RuntimeError):
    pass


class DeepSeekClient:
    def __init__(self) -> None:
        self.enabled = bool(config.LLM_ENABLED and config.DEEPSEEK_API_KEY)
        self.model = config.DEEPSEEK_MODEL
        self.base_url = config.DEEPSEEK_BASE_URL
        self.last_error: str | None = None
        self._client: OpenAI | None = None
        if self.enabled:
            # 本机直连；如未来需要代理，可通过 HTTPS_PROXY 环境变量交给 httpx 处理。
            self._client = OpenAI(
                api_key=config.DEEPSEEK_API_KEY,
                base_url=self.base_url,
                timeout=config.LLM_TIMEOUT_SECONDS,
                max_retries=1,
            )

    @property
    def available(self) -> bool:
        return self.enabled

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "model": self.model,
            "base_url": self.base_url,
            "last_error": self.last_error,
        }

    def ping(self) -> dict[str, Any]:
        content, meta = self._chat(
            [{"role": "user", "content": "只回复两个字：在线"}],
            max_tokens=10, temperature=0.0,
        )
        return {"text": content, "meta": meta}

    def _chat(self, messages: list[dict[str, str]], *, json_mode: bool = False,
              max_tokens: int = 900, temperature: float | None = None) -> tuple[str, dict[str, Any]]:
        if not self._client:
            raise LLMError("LLM 未启用或未配置 DEEPSEEK_API_KEY")
        started = time.time()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": config.LLM_TEMPERATURE if temperature is None else temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 演示环境需把错误变成可展示信息
            # 某些模型/版本不支持 json_object，降级重试一次纯文本模式
            if json_mode:
                kwargs.pop("response_format", None)
                try:
                    resp = self._client.chat.completions.create(**kwargs)
                except Exception as exc2:  # noqa: BLE001
                    self.last_error = str(exc2)
                    raise LLMError(f"DeepSeek 调用失败：{exc2}") from exc2
            else:
                self.last_error = str(exc)
                raise LLMError(f"DeepSeek 调用失败：{exc}") from exc
        latency_ms = int((time.time() - started) * 1000)
        content = (resp.choices[0].message.content or "").strip()
        usage = getattr(resp, "usage", None)
        meta = {
            "model": self.model,
            "latency_ms": latency_ms,
            "prompt_tokens": getattr(usage, "prompt_tokens", None) if usage else None,
            "completion_tokens": getattr(usage, "completion_tokens", None) if usage else None,
        }
        self.last_error = None
        return content, meta

    # ------------------------------------------------------------------
    # 1) 请假消息结构化
    # ------------------------------------------------------------------
    def parse_leave(self, text: str, context: dict[str, Any],
                    employee_hint: str | None = None) -> dict[str, Any]:
        employees = "\n".join(
            f"- {e['employee_id']} {e['name']}（{e['employment_type']}，技能：{e['skill_text']}）"
            for e in context["employees"]
        )
        shifts = "\n".join(
            f"- {s['business_date']} "
            f"{['周一','周二','周三','周四','周五','周六','周日'][datetime.strptime(s['business_date'], '%Y-%m-%d').isoweekday() - 1]} "
            f"{s['template_code']} {s['name']} {s['start_local']}-{s['end_local']}"
            for s in context["shifts"]
        )
        hint = f"\n店长选择/系统提示员工：{employee_hint}" if employee_hint else ""
        system = (
            "你是连锁咖啡店的排班事件解析器。只输出严格 JSON 对象，不要 Markdown、不要解释。"
            "JSON 字段：employee_id, business_date, template_code, start_local, end_local, "
            "leave_type(SICK/PERSONAL/EMERGENCY/ANNUAL/OTHER), reason, confidence(0-1)。"
        )
        user = f"""当前时间：2026-11-27 21:30（Asia/Shanghai，周五晚）。
门店：{context['store']['store_name']}（{context['store']['store_id']}）。
可选员工：
{employees}
可选班次（本周，已列出日期/星期/班次/时间）：
{shifts}{hint}

员工消息：
“{text}”

要求：
1. 优先从消息中识别员工；若消息没写员工，使用系统提示员工；都没有则 employee_id 为 null。
2. **如果消息明确写了周几或日期，business_date 必须选该周几/日期对应的班次**；即使同时出现“明天/明早”，也以明确写出的周几/日期为准。
   例如“周二早班”应选 2026-11-24 的 MORNING，而不是周六。
3. 如果消息只说“明天/明早”，取 2026-11-28（周六）；“今天/今晚”取 2026-11-27（周五）。
4. template_code 必须是 MORNING/MIDDAY/EVENING/CLOSE 之一；business_date 必须是上面可选班次中的日期。
5. start_local/end_local 使用 24 小时制 HH:MM，默认取对应班次起止时间。
6. 若无法确定，confidence 设低，但不要编造不存在的员工或日期。
只输出 JSON。"""
        content, meta = self._chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            json_mode=True, max_tokens=500, temperature=0.0,
        )
        data = _loads_json(content)
        return {"data": data, "meta": meta, "raw": content}

    # ------------------------------------------------------------------
    # 2) 面向店长的解释
    # ------------------------------------------------------------------
    def narrate_change(self, context: dict[str, Any]) -> dict[str, Any]:
        system = "你是连锁咖啡店的值班经理助手，用简洁、负责的中文向店长说明排班调整。"
        user = f"""请基于以下已由工具层校验通过的数据，生成 2-3 句中文《排班变更说明》。
要求：说清“谁替换谁、为什么、合规校验结果、成本变化原因”，不要编造数据，不要使用 Markdown。

{json.dumps(context, ensure_ascii=False, indent=2)}

只输出说明文本。"""
        content, meta = self._chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=360, temperature=0.4,
        )
        return {"text": content.strip(), "meta": meta}

    def narrate_extreme(self, context: dict[str, Any]) -> dict[str, Any]:
        system = "你是连锁咖啡店的值班经理助手，用简洁、负责的中文说明极端缺人时的兜底方案。"
        user = f"""请基于以下数据，生成 3-4 句中文《应急预案说明》，面向店长审批。
要求：说明缺口、为什么不能硬排、建议动作、风险与成本；不要编造数据，不要使用 Markdown。

{json.dumps(context, ensure_ascii=False, indent=2)}

只输出说明文本。"""
        content, meta = self._chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=420, temperature=0.4,
        )
        return {"text": content.strip(), "meta": meta}


def _loads_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM 返回不是合法 JSON：{content[:200]}") from exc
    if not isinstance(value, dict):
        raise LLMError("LLM 返回不是 JSON 对象")
    return value


llm = DeepSeekClient()
