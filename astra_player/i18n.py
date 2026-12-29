"""Offline translations for the application interface."""
import json
import locale
import os
from pathlib import Path

from . import system

LANGUAGES = {
    "": "System default",
    "en": "English",
    "es": "Español",
    "zh-CN": "简体中文",
    "hi": "हिन्दी",
    "ar": "العربية",
    "pt-BR": "Português (Brasil)",
    "bn": "বাংলা",
    "ru": "Русский",
    "ja": "日本語",
    "fr": "Français",
    "de": "Deutsch",
    "id": "Bahasa Indonesia",
    "tr": "Türkçe",
    "ko": "한국어",
    "it": "Italiano",
}
_messages = {}
language = "en"


def configure(preference):
    global language, _messages
    candidates = [preference] if preference else os.environ.get("LANGUAGE", "").split(":")
    system_locale = (os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES")
                     or os.environ.get("LANG") or system.language()
                     or locale.getlocale(getattr(locale, "LC_MESSAGES", locale.LC_CTYPE))[0])
    candidates.append(system_locale or "")
    language = "en"
    for candidate in candidates:
        code = candidate.replace("_", "-").split(".")[0].lower().split("-")[0]
        code = {"zh": "zh-CN", "pt": "pt-BR", "in": "id"}.get(code, code)
        if code and code in LANGUAGES:
            language = code
            break
    _messages = {}
    if language != "en":
        path = Path(__file__).with_name("locales") / f"{language}.json"
        try:
            _messages = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass


def tr(message):
    return _messages.get(message, message)
