import requests

from app.ai.providers.base_provider import BaseLLMProvider
from app.core.config import settings
from app.core.logger import logger


MISTRAL_API_URL = "https://api.mistral.ai/v1/chat/completions"


class MistralProvider(BaseLLMProvider):
    def generate(
        self,
        messages: list[dict],
        model_name: str,
        temperature: float,
        max_tokens: int,
    ) -> dict:
        api_key = settings.mistral_api_key

        if not api_key:
            logger.error("mistral_api_key_missing")
            return {
                "success": False,
                "error": "MISTRAL_API_KEY is missing",
            }

        try:
            payload = {
                "model": model_name,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "response_format": {"type": "text"},
            }
            # Large is a reasoning model and can spend a small reply budget
            # entirely on hidden thinking tokens. Keep reasoning deliberately
            # low for conversational support so there is room for user-facing text.
            if model_name.lower().startswith("mistral-large"):
                payload["reasoning_effort"] = "low"

            response = requests.post(
                MISTRAL_API_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=45,
            )
            data = response.json()
        except requests.Timeout:
            logger.error("mistral_timeout")
            return {
                "success": False,
                "error": "mistral_timeout",
            }
        except Exception as exc:
            logger.exception("mistral_error")
            return {
                "success": False,
                "error": str(exc),
            }

        if not response.ok:
            error = data.get("message") or data.get("error") or data.get("detail") or "unknown_error"
            if isinstance(error, dict):
                error = error.get("message") or error.get("type") or "provider_error"
            logger.error(
                "mistral_chat_rejected status=%s model=%s error=%s",
                response.status_code, model_name, str(error)[:400],
            )
            return {
                "success": False,
                "status_code": response.status_code,
                "error": str(error)[:400],
            }

        choices = data.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else {}
        message = choice.get("message") or {}
        content = message.get("content")
        if content is None or content == "":
            finish_reason = choice.get("finish_reason") or "unknown"
            logger.error(
                "mistral_chat_empty_completion model=%s finish_reason=%s choice_count=%s",
                model_name, finish_reason, len(choices),
            )
            return {
                "success": False,
                "error": "mistral_empty_completion",
                "finish_reason": finish_reason,
            }

        return {
            "success": True,
            "provider": "MISTRAL",
            "model": model_name,
            "content": content,
            "raw": data,
        }

