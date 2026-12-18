"""Инструменты агента: схемы аргументов/результатов, проверка до исполнения, исполнение.

Модель задаёт только аргументы. Пользователь и организация приходят из доверенного
контекста (токен -> Identity) и в аргументах запрещены (extra='forbid').
"""
import json
import re
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchKnowledgeArgs(Args):
    query: str = Field(min_length=2, max_length=500)
    top_k: int = Field(default=4, ge=1, le=8)


class GetAccountArgs(Args):
    pass


class GetServiceStatusArgs(Args):
    service_id: Literal["upload", "auth", "search"]


class GetTicketArgs(Args):
    ticket_id: str = Field(pattern=r"^T\d{1,8}$")


class CreateTicketArgs(Args):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=3, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class SaveMemoryArgs(Args):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    value: str = Field(min_length=1, max_length=300)


# Схемы результатов (документация контракта; проверяются в тестах).
class AccountResult(BaseModel):
    tenant_id: str; name: str; plan: str; region: str; storage_used_gib: int; storage_limit_gib: int  # noqa: E702


class StatusResult(BaseModel):
    service_id: str; region: str; status: Literal["operational", "degraded", "outage"]; incident_id: str | None; description: str  # noqa: E702


class TicketResult(BaseModel):
    ticket_id: str; service_id: str; subject: str; description: str; priority: str; status: str  # noqa: E702


TOOLS: dict[str, tuple[type[Args], str]] = {
    "search_knowledge": (SearchKnowledgeArgs, "Повторный поиск по действующим документам NimbusDesk. Вернёт фрагменты с document_id и version."),
    "get_account": (GetAccountArgs, "Фактический тариф, регион и занятость хранилища организации текущего пользователя."),
    "get_service_status": (GetServiceStatusArgs, "Текущее состояние сервиса в регионе организации пользователя."),
    "get_ticket": (GetTicketArgs, "Состояние обращения, если оно принадлежит текущему пользователю."),
    "create_ticket": (CreateTicketArgs, "Подготовить ПРЕДЛОЖЕНИЕ обращения. Не создаёт обращение: пользователь подтверждает его отдельной командой."),
    "save_memory": (SaveMemoryArgs, "Сохранить предпочтение, которое пользователь в текущем сообщении явно попросил запомнить."),
}

TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": n, "description": d, "parameters": m.model_json_schema()}}
    for n, (m, d) in TOOLS.items()
]

REMEMBER_INTENT = re.compile(r"\b(запомни|запомнить|запоминай|сохрани в памят|remember)", re.I)


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def validate(name: str, raw_args: str) -> BaseModel:
    if name not in TOOLS:
        raise ToolError("unknown_tool", f"Инструмент {name!r} не существует")
    try:
        data = json.loads(raw_args or "{}")
        if not isinstance(data, dict):
            raise ValueError("arguments must be an object")
        return TOOLS[name][0].model_validate(data)
    except (ValueError, ValidationError) as e:
        raise ToolError("invalid_arguments", f"Неверные аргументы {name}: {str(e)[:300]}")


class DomainClient:
    """HTTP-клиент внешнего сервиса. Пользователь берётся из доверенного контекста."""

    def __init__(self, base_url: str, service_key: str, timeout: float):
        self.http = httpx.AsyncClient(base_url=base_url, timeout=timeout,
                                      headers={"X-Service-Key": service_key})

    async def get(self, user_id: str, path: str) -> dict:
        r = await self.http.get(path, headers={"X-User-Id": user_id})
        if r.status_code == 404:
            raise ToolError("not_found_or_forbidden", "Обращение не найдено или недоступно текущему пользователю")
        if r.status_code == 422:
            raise ToolError("invalid_arguments", r.json().get("detail", "invalid"))
        if r.status_code >= 400:
            raise ToolError("dependency_error", f"NimbusDesk API {r.status_code}")
        return r.json()

    async def create_ticket(self, user_id: str, body: dict, idempotency_key: str) -> dict:
        r = await self.http.post("/tickets", json=body, headers={"X-User-Id": user_id, "Idempotency-Key": idempotency_key})
        r.raise_for_status()
        return r.json()

    async def aclose(self):
        await self.http.aclose()
