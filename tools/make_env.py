"""Создать .env из .env.example со случайными токенами пользователей и SERVICE_KEY."""
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
lines = []
for line in (root / ".env.example").read_text().splitlines():
    key = line.split("=", 1)[0]
    if key == "SERVICE_KEY" or key.startswith("TOKEN_"):
        line = f"{key}={secrets.token_urlsafe(24)}"
    lines.append(line)
(root / ".env").write_text("\n".join(lines) + "\n")
print("создан .env: впишите LLM_API_KEY (и при необходимости LLM_BASE_URL/LLM_MODEL/EMBED_*)")
