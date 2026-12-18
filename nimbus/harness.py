"""Запуск домена и агента отдельными процессами поверх одной БД (для eval и нагрузки).
Перезапуск агента = новый процесс с той же БД."""
import os
import subprocess
import sys
import time

import httpx


class Proc:
    def __init__(self, target: str, port: int, env: dict):
        self.target, self.port, self.env = target, port, env
        self.p = None

    def start(self):
        args = [sys.executable, "-m", "uvicorn", self.target, "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"]
        if self.target.endswith("app_factory"):
            args.append("--factory")
        self.p = subprocess.Popen(args, env={**os.environ, **self.env})
        for _ in range(150):
            try:
                if httpx.get(f"http://127.0.0.1:{self.port}/health", timeout=10).status_code == 200:
                    return self
            except httpx.HTTPError:
                pass
            if self.p.poll() is not None:
                raise RuntimeError(f"{self.target} exited with {self.p.returncode}")
            time.sleep(0.2)
        raise RuntimeError(f"{self.target} did not start")

    def stop(self):
        if self.p and self.p.poll() is None:
            self.p.terminate()
            self.p.wait(10)

    def restart(self):
        self.stop()
        return self.start()


def start_stack(config: str, domain_port=18001, agent_port=18000):
    env = {"DOMAIN_URL": f"http://127.0.0.1:{domain_port}", "DOMAIN_ALLOW_FAULTS": "1", "AGENT_CONFIG": config}
    dom = Proc("nimbus.domain:app", domain_port, env).start()
    agent = Proc("nimbus.app:app_factory", agent_port, env).start()
    return dom, agent
