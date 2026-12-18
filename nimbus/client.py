"""Минимальный CLI-клиент.

  python -m nimbus.client [--user alice] chat DIALOG "текст"
  python -m nimbus.client remember KEY "значение" | forget KEY | memory
  python -m nimbus.client confirm PROPOSAL_ID [--key KEY]   # отдельная команда подтверждения
  python -m nimbus.client request REQUEST_ID | history DIALOG | health
"""
import argparse
import asyncio
import json
import os
import sys
import time
import uuid

import httpx

BASE = os.environ.get("AGENT_URL", "http://localhost:8000")


def token_for(user: str) -> str:
    t = os.environ.get(f"TOKEN_{user.upper()}")
    if not t:
        sys.exit(f"нет TOKEN_{user.upper()} в окружении")
    return t


async def chat_stream(http: httpx.AsyncClient, token: str, dialog: str, text: str, key: str | None = None,
                      on_event=None) -> dict:
    """POST + разбор SSE. Время до первого текста считается по первому непустому событию text."""
    t0 = time.monotonic()
    out = {"events": [], "text": "", "ttft_ms": None, "state": None, "request_id": None, "proposals": [], "http_status": None}
    async with http.stream("POST", f"/dialogs/{dialog}/messages", json={"text": text, "idempotency_key": key},
                           headers={"Authorization": f"Bearer {token}"}) as r:
        out["http_status"] = r.status_code
        if r.status_code != 200:
            out["state"] = "rejected"
            out["error"] = (await r.aread()).decode()
            return out
        event = None
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                out["events"].append({"event": event, "data": data})
                if on_event:
                    on_event(event, data)
                if event == "start":
                    out["request_id"] = data["request_id"]
                elif event == "text":
                    if out["ttft_ms"] is None and data["delta"].strip():
                        out["ttft_ms"] = round((time.monotonic() - t0) * 1000, 1)
                    out["text"] += data["delta"]
                elif event == "proposal":
                    out["proposals"].append(data)
                elif event == "finish":
                    out["state"], out["reason"] = data["state"], data.get("reason")
    out["total_ms"] = round((time.monotonic() - t0) * 1000, 1)
    return out


def printer(event, data):
    if event == "text":
        print(data["delta"], end="", flush=True)
    elif event == "proposal":
        c = data["content"]
        print(f"\n\n[proposal] id={data['proposal_id']} hash={data['content_hash']}\n  {c['priority']} {c['service_id']}: "
              f"{c['subject']}\n  {c['description']}\n  подтвердить: python -m nimbus.client confirm {data['proposal_id']}", flush=True)
    elif event in ("start", "finish", "tool"):
        print(f"\n[{event}] {json.dumps(data, ensure_ascii=False)}", file=sys.stderr, flush=True)


async def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=os.environ.get("NIMBUS_USER", "alice"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chat"); c.add_argument("dialog"); c.add_argument("text"); c.add_argument("--key")  # noqa: E702
    r = sub.add_parser("remember"); r.add_argument("key"); r.add_argument("value")  # noqa: E702
    sub.add_parser("forget").add_argument("key")
    sub.add_parser("memory")
    cf = sub.add_parser("confirm"); cf.add_argument("proposal_id"); cf.add_argument("--key")  # noqa: E702
    sub.add_parser("request").add_argument("request_id")
    sub.add_parser("history").add_argument("dialog")
    sub.add_parser("health")
    a = ap.parse_args(argv)
    async with httpx.AsyncClient(base_url=BASE, timeout=180) as http:
        if a.cmd == "health":
            print(json.dumps((await http.get("/health")).json(), indent=2, ensure_ascii=False)); return  # noqa: E702
        h = {"Authorization": f"Bearer {token_for(a.user)}"}
        if a.cmd == "chat":
            res = await chat_stream(http, h["Authorization"][7:], a.dialog, a.text, a.key, printer)
            if res["state"] == "rejected":
                print(f"HTTP {res['http_status']}: {res['error']}")
            print()
            return
        if a.cmd == "remember":
            resp = await http.put(f"/memory/{a.key}", json={"value": a.value}, headers=h)
        elif a.cmd == "forget":
            resp = await http.delete(f"/memory/{a.key}", headers=h)
        elif a.cmd == "memory":
            resp = await http.get("/memory", headers=h)
        elif a.cmd == "confirm":
            p = (await http.get(f"/proposals/{a.proposal_id}", headers=h))
            if p.status_code != 200:
                print(p.status_code, p.text); return  # noqa: E702
            resp = await http.post(f"/proposals/{a.proposal_id}/confirm", json={"content_hash": p.json()["content_hash"]},
                                   headers={**h, "Idempotency-Key": a.key or f"cli-{uuid.uuid4()}"})
        elif a.cmd == "request":
            resp = await http.get(f"/requests/{a.request_id}", headers=h)
        else:
            resp = await http.get(f"/dialogs/{a.dialog}/messages", headers=h)
        print(resp.status_code, json.dumps(resp.json(), indent=2, ensure_ascii=False, default=str))


if __name__ == "__main__":
    asyncio.run(main())
