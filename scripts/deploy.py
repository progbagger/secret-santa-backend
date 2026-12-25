"""Ограниченная SSH-команда и серверная выкладка backend-стека."""

import fcntl
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

ADDRESS = Path("/run/secret-santa-backend-deploy.sock")
COMMAND = re.compile(rb"deploy ([0-9a-f]{40})")
SHA = re.compile(r"[0-9a-f]{40}")
OK = b"\0OK\n"
ERROR = b"\0ERROR\n"
APP_SERVICES = ("token-issuer", "backend")
NETWORK_ALIASES = {"token-issuer": "santa-token-issuer", "backend": "santa-api"}

# Выполняется внутри token-issuer: сервисный секрет и токен не покидают контейнер.
CHECK_API = """\
import base64
import http.client
import json
import os

secret = os.environ["TOKEN_BOT_CLIENT_SECRET"]
authorization = "Basic " + base64.b64encode(f"bot:{secret}".encode()).decode("ascii")
issuer = http.client.HTTPConnection("santa-token-issuer", 8000, timeout=5)
issuer.request("POST", "/token", "grant_type=client_credentials", {
    "Authorization": authorization,
    "Content-Type": "application/x-www-form-urlencoded",
})
response = issuer.getresponse()
if response.status != 200:
    raise SystemExit(1)
token = json.loads(response.read(8192))["access_token"]
issuer.close()

backend = http.client.HTTPConnection("santa-api", 8000, timeout=5)
# Нулевой UUID не генерируется при создании игр. Проверяем прохождение авторизации без изменения данных.
path = "/api/v1/users/9223372036854775807/games/00000000-0000-0000-0000-000000000000"
backend.request("GET", path)
response = backend.getresponse()
if response.status != 401:
    raise SystemExit(1)
response.read()
backend.request("GET", path, headers={"Authorization": f"Bearer {token}"})
response = backend.getresponse()
raise SystemExit(int(response.status != 404))
"""


class DeployError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Deployment:
    checkout: Path
    state_directory: Path
    project: str
    shared_network: str
    sha: str

    @property
    def image(self) -> str:
        return f"{self.project}-app:{self.sha}"

    def run(
        self, *command: str, step: str, timeout: int = 30, allowed: tuple[int, ...] = (0,)
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                command,
                cwd=self.checkout,
                env=os.environ | {"BACKEND_IMAGE": self.image},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise DeployError(f"{step}: превышено время ожидания") from None
        if result.returncode not in allowed:
            raise DeployError(f"{step}: код выхода {result.returncode}")
        return result

    def compose(self, *args: str, step: str, timeout: int = 30) -> str:
        return self.run(
            "docker",
            "compose",
            "--project-name",
            self.project,
            "-f",
            "compose.yml",
            "-f",
            "compose.override.yaml",
            *args,
            step=step,
            timeout=timeout,
        ).stdout.strip()

    def ancestor(self, older: str, newer: str) -> bool:
        return (
            self.run(
                "git", "merge-base", "--is-ancestor", older, newer, step="Проверка истории Git", allowed=(0, 1)
            ).returncode
            == 0
        )

    def check_compose(self) -> None:
        config = json.loads(self.compose("config", "--no-env-resolution", "--format", "json", step="Проверка Compose"))
        network = next(
            (
                key
                for key, value in config["networks"].items()
                if value["name"] == self.shared_network and value.get("external") is True
            ),
            None,
        )
        services = config["services"]
        if any(services[service]["image"] != self.image for service in APP_SERVICES):
            raise DeployError("Backend и token-issuer должны использовать образ выбранного SHA")
        if (
            network is None
            or any(
                alias not in (services[service]["networks"].get(network) or {}).get("aliases", ())
                for service, alias in NETWORK_ALIASES.items()
            )
            or network in services["postgres"]["networks"]
            or any(service.get("ports") for service in services.values())
            or config["volumes"]["postgres-data"]["name"] != f"{self.project}_postgres-data"
        ):
            raise DeployError("Проверьте внутреннюю сеть, порты и том PostgreSQL в production override")

    def is_running(self) -> bool:
        containers = self.compose("ps", "--all", "--quiet", *APP_SERVICES, step="Проверка контейнеров").splitlines()
        if len(containers) != len(APP_SERVICES):
            return False
        result = self.run(
            "docker",
            "container",
            "inspect",
            "--format",
            "{{.Config.Image}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
            *containers,
            step="Проверка запущенного образа",
        )
        return result.stdout.splitlines() == [f"{self.image} running healthy"] * len(APP_SERVICES)

    def check_api(self) -> None:
        self.compose("exec", "-T", "token-issuer", "python", "-c", CHECK_API, step="Проверка выдачи токена и API")

    def deploy(self, report: Callable[[str], None]) -> None:
        with (self.state_directory / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeployError("Уже выполняется другая операция деплоя") from None
            self.deploy_locked(report)

    def deploy_locked(self, report: Callable[[str], None]) -> None:
        if self.run("git", "status", "--porcelain", step="Проверка checkout").stdout:
            raise DeployError("В рабочем каталоге есть локальные изменения")
        report(f"Проверка SHA {self.sha} в origin/main")
        self.run("git", "fetch", "--no-tags", "origin", "refs/heads/main", step="Получение origin/main", timeout=120)
        kind = self.run("git", "cat-file", "-t", self.sha, step="Проверка коммита", allowed=(0, 128)).stdout.strip()
        if kind != "commit" or not self.ancestor(self.sha, "FETCH_HEAD"):
            raise DeployError("SHA не принадлежит origin/main")
        if (
            self.run(
                "git",
                "cat-file",
                "-e",
                f"{self.sha}:scripts/secret-santa-backend-deploy.socket",
                allowed=(0, 128),
                step="Проверка поддержки деплоя",
            ).returncode
            != 0
        ):
            raise DeployError("Этот SHA ещё не поддерживает серверный деплой")

        revision_file = self.state_directory / "started-revision"
        if revision_file.exists():
            started = revision_file.read_text().strip()
            if not SHA.fullmatch(started):
                raise DeployError("Некорректный SHA в состоянии деплоя")
            if started != self.sha:
                if self.ancestor(self.sha, started):
                    report(f"Пропущен устаревший SHA {self.sha}: уже начато обновление до {started}")
                    return
                if not self.ancestor(started, self.sha):
                    raise DeployError("Истории запрошенного SHA и последней попытки разошлись")

        self.run("git", "switch", "--detach", "--no-overwrite-ignore", self.sha, step="Переключение checkout")
        self.check_compose()
        if self.is_running():
            self.check_api()
            report(f"Версия {self.sha} уже работает")
            return

        report(f"Сборка образа для {self.sha}")
        self.compose("build", "backend", step="Сборка образа", timeout=900)
        self.compose(
            "up",
            "--detach",
            "--wait",
            "--wait-timeout",
            "60",
            "--no-recreate",
            "postgres",
            step="Ожидание PostgreSQL",
            timeout=90,
        )
        temporary = revision_file.with_suffix(".tmp")
        temporary.write_text(f"{self.sha}\n")
        temporary.replace(revision_file)
        self.compose("stop", "--timeout", "20", "backend", step="Остановка прежнего backend", timeout=45)

        for service in APP_SERVICES:
            stage = "Запуск token-issuer" if service == "token-issuer" else "Миграции Alembic и запуск backend"
            report(stage)
            self.compose(
                "up",
                "--detach",
                "--no-build",
                "--no-deps",
                "--pull",
                "never",
                "--wait",
                "--wait-timeout",
                "90",
                service,
                step=stage,
                timeout=120,
            )
        if not self.is_running():
            raise DeployError("Оба сервиса должны быть готовы и использовать собранный образ")
        self.check_api()
        report(f"Версия {self.sha} развёрнута, backend и token-issuer готовы")


def request(original_command: bytes) -> int:
    if not (command := COMMAND.fullmatch(original_command)):
        print("SSH-ключ разрешает только deploy с полным SHA", file=sys.stderr)
        return 1

    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(1500)
            connection.connect(str(ADDRESS))
            connection.sendall(command[1] + b"\n")
            connection.shutdown(socket.SHUT_WR)
            with connection.makefile("rb") as response:
                while line := response.readline(1024):
                    if line in (OK, ERROR):
                        return 0 if line == OK else 1
                    print(line.decode("utf-8", errors="replace").rstrip("\n"), flush=True)
    except OSError:
        pass
    print("Служба деплоя не вернула результат", file=sys.stderr)
    return 1


def serve(connection: socket.socket, deploy: Callable[[str, Callable[[str], None]], None]) -> int:
    def send(payload: bytes) -> None:
        # Потеря SSH-соединения не должна прерывать начатую выкладку.
        with suppress(OSError):
            connection.sendall(payload)

    def report(message: str) -> None:
        print(message, flush=True)
        send(message.encode() + b"\n")

    connection.settimeout(5)
    try:
        with connection.makefile("rb") as incoming:
            payload = incoming.read(42)
        sha, separator, extra = payload.decode("ascii").partition("\n")
        if not separator or extra or not SHA.fullmatch(sha):
            raise DeployError("Нужен один полный SHA")
        deploy(sha, report)
    except DeployError as error:
        report(f"Ошибка деплоя: {error}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        report(f"Ошибка окружения деплоя ({type(error).__name__})")
    else:
        send(OK)
        return 0
    send(ERROR)
    return 1


def main() -> int:
    match sys.argv[1:]:
        case ["request"]:
            return request(os.environb.get(b"SSH_ORIGINAL_COMMAND", b""))
        case ["serve"]:
            os.environ.clear()
            os.environ.update(
                {
                    "HOME": "/root",
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_TERMINAL_PROMPT": "0",
                }
            )

            def deploy(sha: str, report: Callable[[str], None]) -> None:
                Deployment(
                    Path.cwd(),
                    Path("/var/lib/secret-santa-backend-deploy"),
                    "secret-santa-backend",
                    "secret-santa-services",
                    sha,
                ).deploy(report)

            with socket.socket(fileno=0) as connection:
                return serve(connection, deploy)
        case _:
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
