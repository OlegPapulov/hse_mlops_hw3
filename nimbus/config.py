"""Загрузка версионируемой конфигурации и секретов из окружения."""
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def load_config(name: str | None = None) -> dict:
    name = name or os.environ.get("AGENT_CONFIG", "baseline")
    path = ROOT / "conf" / f"{name}.yaml"
    cfg = yaml.safe_load(path.read_text())
    if parent := cfg.pop("inherit", None):
        cfg = _merge(yaml.safe_load((ROOT / "conf" / parent).read_text()), cfg)
    if os.environ.get("LLM_MODEL"):
        cfg["model"]["chat"] = os.environ["LLM_MODEL"]
    if os.environ.get("EMBED_MODEL"):
        cfg["embeddings"]["model"] = os.environ["EMBED_MODEL"]
    prompt = (ROOT / cfg["prompt_file"]).read_text()
    from nimbus.tools import TOOL_SCHEMAS  # локально: избегаем цикла импорта

    cfg["prompt"] = prompt
    cfg["versions"] = {
        "config_name": name,
        "config_version": cfg["config_version"],
        "config_sha": _sha(json.dumps({k: v for k, v in cfg.items() if k != "prompt"}, sort_keys=True).encode()),
        "prompt_sha": _sha(prompt.encode()),
        "tools_sha": _sha(json.dumps(TOOL_SCHEMAS, sort_keys=True).encode()),
        "corpus_sha": _sha((ROOT / "data" / "knowledge.jsonl").read_bytes()),
        "code_version": code_version(),
    }
    return cfg


@lru_cache
def code_version() -> str:
    if v := os.environ.get("GIT_SHA"):
        return v
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, timeout=2).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str


def user_tokens() -> dict[str, str]:
    """token -> user_id. Токены — непрозрачные строки из .env (TOKEN_ALICE=...)."""
    out = {}
    for k, v in os.environ.items():
        if k.startswith("TOKEN_") and v:
            out[v] = k[len("TOKEN_"):].lower()
    return out


def secrets() -> list[str]:
    """Все значения, которые нельзя писать в трассы."""
    keys = ["LLM_API_KEY", "EMBED_API_KEY", "SERVICE_KEY", "DATABASE_URL"]
    return [v for k, v in os.environ.items() if (k in keys or k.startswith("TOKEN_")) and v and len(v) >= 6]


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://nimbus:nimbus@localhost:5432/nimbus")
