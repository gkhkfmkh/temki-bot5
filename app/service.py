from __future__ import annotations

import httpx

from .config import settings


class ProviderNotConfigured(RuntimeError):
    pass


class ProviderError(RuntimeError):
    pass


async def generate_reply(history: list[dict[str, str]], user_message: str) -> str:
    if not (settings.ai_base_url and settings.ai_api_key and settings.ai_model):
        raise ProviderNotConfigured(
            "ИИ-провайдер ещё не настроен. Администратору нужно заполнить AI_BASE_URL, AI_API_KEY и AI_MODEL."
        )

    messages = [{"role": "system", "content": settings.ai_system_prompt}]
    messages.extend(history[-12:])
    messages.append({"role": "user", "content": user_message})
    payload = {
        "model": settings.ai_model,
        "messages": messages,
        "max_tokens": settings.ai_max_output_tokens,
        "temperature": 0.7,
    }
    url = settings.ai_base_url.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(50.0, connect=10.0)) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {settings.ai_api_key}", "Content-Type": "application/json"},
                json=payload,
            )
        if response.status_code >= 400:
            detail = response.text[:400]
            raise ProviderError(f"Провайдер вернул HTTP {response.status_code}: {detail}")
        data = response.json()
        answer = data["choices"][0]["message"]["content"]
        if isinstance(answer, list):
            answer = "\n".join(str(item.get("text", "")) for item in answer if isinstance(item, dict))
        answer = str(answer).strip()
        if not answer:
            raise ProviderError("Провайдер вернул пустой ответ")
        return answer[:12000]
    except httpx.TimeoutException as exc:
        raise ProviderError("Время ожидания ответа ИИ истекло") from exc
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
        if isinstance(exc, ProviderError):
            raise
        raise ProviderError(f"Ошибка запроса к ИИ-провайдеру: {exc}") from exc
