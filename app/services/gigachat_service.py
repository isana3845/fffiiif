from __future__ import annotations
import json
import logging
from pathlib import Path
from app.config import settings

logger = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "gigachat_system.txt"

def _load_system_prompt() -> str:
    if PROMPT_PATH.exists():
        return PROMPT_PATH.read_text(encoding="utf-8").strip()
    return "Ты помощник менеджера системы \"Умный автозаказ\". Объясняй рекомендации кратко и по фактам."

def is_enabled() -> bool:
    return bool(settings.gigachat_enabled and settings.gigachat_credentials)

def explain(context: dict) -> str:
    """Synchronous call to GigaChat. Returns explanation text."""
    if not settings.gigachat_enabled:
        return "Объяснения отключены. Основные функции автозаказа работают в штатном режиме."
    if not settings.gigachat_credentials:
        return "Не настроен доступ к сервису объяснений. Основные функции автозаказа работают в штатном режиме."

    try:
        from gigachat import GigaChat
    except Exception as e:
        raise RuntimeError(f"GigaChat SDK не установлен: {e}")

    system_prompt = _load_system_prompt()
    user_message = (
        "Контекст расчёта (используй только эти данные):\n"
        + json.dumps(context, ensure_ascii=False, indent=2)
        + "\n\nЗадача: объясни менеджеру, почему рекомендовано именно такое количество. "
          "Если есть причина пересчёта — объясни её. Если в контексте есть условия (погода, праздник, акция, мероприятие и т.д.), объясни, как они повлияли на рекомендацию. "
          "Если данных недостаточно — скажи об этом. "
          "Не придумывай цифры."
    )

    kwargs = dict(
        credentials=settings.gigachat_credentials,
        scope=settings.gigachat_scope,
        model=settings.gigachat_model,
        timeout=settings.gigachat_timeout,
        verify_ssl_certs=settings.gigachat_verify_ssl_certs,
    )
    ca = (settings.gigachat_ca_bundle_file or "").strip()
    if ca:
        kwargs["ca_bundle_file"] = ca

    last_err = None
    for attempt in range(max(1, settings.gigachat_max_retries + 1)):
        try:
            with GigaChat(**kwargs) as giga:
                # Try modern SDK chat with messages
                try:
                    from gigachat.models import Chat, Messages, MessagesRole
                    payload = Chat(
                        messages=[
                            Messages(role=MessagesRole.SYSTEM, content=system_prompt),
                            Messages(role=MessagesRole.USER, content=user_message),
                        ],
                        temperature=0.2,
                        max_tokens=700,
                    )
                    resp = giga.chat(payload)
                except Exception:
                    # fallback: simple string chat
                    resp = giga.chat(system_prompt + "\n\n" + user_message)
                content = resp.choices[0].message.content
                return (content or "").strip()
        except Exception as e:
            last_err = e
            logger.warning("GigaChat attempt %s failed: %s", attempt + 1, e)
    raise RuntimeError(str(last_err))
