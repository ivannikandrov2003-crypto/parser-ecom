"""Настройки AI-контура и провайдера GigaChat."""

import os

from dotenv import load_dotenv

load_dotenv()

GIGACHAT_CLIENT_ID = os.getenv("GIGACHAT_CLIENT_ID", "")
GIGACHAT_CLIENT_SECRET = os.getenv("GIGACHAT_CLIENT_SECRET", "")
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
GIGACHAT_CA_BUNDLE = os.getenv("GIGACHAT_CA_BUNDLE", "")
GIGACHAT_CHAT_MODEL = "GigaChat-2"  # Lite, обычная генерация текста.

AI_POLL_SECONDS = int(os.getenv("AI_POLL_SECONDS", "5"))
NEWS_MAX_KEYWORDS = int(os.getenv("NEWS_MAX_KEYWORDS", "8"))
