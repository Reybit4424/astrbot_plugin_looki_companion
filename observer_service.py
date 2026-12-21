from __future__ import annotations

import json
import re
from typing import Any


OBSERVATION_KINDS = {"user_stated", "bot_observation", "shared_experience"}


def _plain(value: Any) -> str:
    return " ".join(str(value or "").split())


def parse_diary_response(text: Any) -> dict[str, Any]:
    """解析单次模型调用的日记与观察结果；旧版纯文本日记仍可使用。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("模型未返回日记正文")
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, re.IGNORECASE | re.DOTALL)
    json_text = fenced.group(1).strip() if fenced else raw
    if not fenced and not json_text.startswith("{"):
        return {"diary": raw, "observations": [], "structured": False}
    try:
        payload = json.loads(json_text)
    except json.JSONDecodeError as exc:
        raise ValueError("模型返回的 JSON 无法解析") from exc
    if not isinstance(payload, dict):
        raise ValueError("模型返回的 JSON 不是对象")
    diary = payload.get("diary")
    observations = payload.get("observations", [])
    if not isinstance(diary, str) or not diary.strip():
        raise ValueError("模型 JSON 缺少日记正文")
    if not isinstance(observations, list) or not all(isinstance(item, dict) for item in observations):
        raise ValueError("模型 JSON 的 observations 格式无效")
    return {
        "diary": diary.strip(),
        "observations": observations,
        "structured": True,
    }


def prepare_observations(payload: dict[str, Any], turns: list[dict[str, Any]]) -> dict[str, Any]:
    """只保留能对应到本轮原始问答、且含原文证据的观察。"""
    sources = {str(row["id"]): row for row in turns}
    notes: list[dict[str, Any]] = []
    rejected = 0
    for item in payload.get("observations", [])[:8]:
        source = sources.get(str(item.get("source_turn_id") or ""))
        kind = str(item.get("kind") or "")
        content = _plain(item.get("content"))
        evidence = _plain(item.get("evidence"))
        if not source or kind not in OBSERVATION_KINDS or not content or not evidence:
            rejected += 1
            continue
        if len(content) > 500 or len(evidence) > 300:
            rejected += 1
            continue
        user_text = _plain(source.get("user_text"))
        haystack = user_text + "\n" + _plain(source.get("bot_text"))
        if evidence not in haystack or (kind == "user_stated" and evidence not in user_text):
            rejected += 1
            continue
        notes.append({
            "source_turn_id": source["id"],
            "day": source["day"],
            "kind": kind,
            "content": content,
            "evidence": evidence,
        })
    return {"notes": notes, "rejected": rejected}


def history_context(history: Any, limit: int = 12) -> list[dict[str, str]]:
    """从原生会话提取真实问答，不带 system、工具结果或图片地址。"""
    if isinstance(history, str):
        try:
            history = json.loads(history or "[]")
        except json.JSONDecodeError:
            return []
    if not isinstance(history, list):
        return []
    result: list[dict[str, str]] = []
    for item in history:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(part.get("text") or "") for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        text = _plain(content)
        if text:
            result.append({"role": item["role"], "content": text[:1200]})
    return result[-max(1, limit):]
