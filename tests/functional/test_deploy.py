import fcntl
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER = """\
import runpy
import socket
import sys
from pathlib import Path

script, checkout, state, project, network = sys.argv[1:]
code = runpy.run_path(script)

def deploy(sha, report):
    code["Deployment"](Path(checkout), Path(state), project, network, sha).deploy(report)

with socket.socket(fileno=0) as connection:
    raise SystemExit(code["serve"](connection, deploy))
"""
OVERRIDE = """\
services:
  backend:
    ports: !reset []
    networks:
      default:
      shared:
        aliases: [santa-api]
  token-issuer:
    ports: !reset []
    networks:
      default:
      shared:
        aliases: [santa-token-issuer]
  postgres:
    ports: !reset []
networks:
  shared:
    name: {network}
    external: true
"""
MIGRATION = """\
from alembic import op

revision = "0008"
down_revision = "0007"

def upgrade():
    op.execute({statement!r})
"""


def command(directory: Path, *args: str, timeout: int = 120) -> str:
    result = subprocess.run(args, cwd=directory, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return result.stdout.strip()


@pytest.fixture(scope="session")
def deploy_image() -> Iterator[str]:
    if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True, timeout=15).returncode:
        pytest.skip("Для тестов деплоя нужен работающий Docker")
    image = f"backend-deploy-test:{uuid4().hex[:12]}"
    try:
        command(ROOT, "docker", "build", "--tag", image, ".", timeout=360)
        yield image
    finally:
        subprocess.run(["docker", "image", "rm", image], capture_output=True, timeout=30)


@dataclass(frozen=True, slots=True)
class DeployServer:
    project: str
    shared_network: str
    upstream: Path
    checkout: Path
    state: Path
    first_sha: str

    def compose(self, *args: str) -> str:
        return command(
            self.checkout,
            "docker",
            "compose",
            "--project-name",
            self.project,
            "-f",
            "compose.yml",
            "-f",
            "compose.override.yaml",
            *args,
        )

    def container(self, service: str) -> str:
        return self.compose("ps", "--quiet", service)

    def sql(self, statement: str) -> str:
        return self.compose("exec", "-T", "postgres", "psql", "-U", "secret_santa", "-Atc", statement)

    def commit(self, statement: str) -> str:
        migration = self.upstream / "0008_deploy_test.py"
        migration.write_text(MIGRATION.format(statement=statement))
        with (self.upstream / "Dockerfile").open("a") as file:
            file.write("COPY 0008_deploy_test.py /app/alembic/versions/\n")
        command(self.upstream, "git", "add", ".")
        command(self.upstream, "git", "commit", "-m", "Новая миграция")
        return command(self.upstream, "git", "rev-parse", "HEAD")

    def deploy(self, sha: str) -> tuple[int, str]:
        client, worker = socket.socketpair()
        with client, worker:
            arguments = (
                sys.executable,
                "-c",
                RUNNER,
                str(ROOT / "scripts/deploy.py"),
                str(self.checkout),
                str(self.state),
                self.project,
                self.shared_network,
            )
            with subprocess.Popen(
                arguments, stdin=worker.fileno(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            ) as process:
                worker.close()
                try:
                    client.settimeout(240)
                    client.sendall(f"{sha}\n".encode())
                    client.shutdown(socket.SHUT_WR)
                    with client.makefile("rb") as stream:
                        response = stream.read()
                    _, errors = process.communicate(timeout=10)
                finally:
                    if process.poll() is None:
                        process.kill()
        message, _, status = response.rpartition(b"\0")
        assert not errors, errors.decode()
        assert (process.returncode, status) in ((0, b"OK\n"), (1, b"ERROR\n")), response
        return (0 if status == b"OK\n" else 1), message.decode()


@pytest.fixture
def deploy_server(tmp_path: Path, deploy_image: str) -> Iterator[DeployServer]:
    project = f"backend-deploy-{uuid4().hex[:12]}"
    shared_network = f"{project}-services"
    upstream, checkout, state = (tmp_path / name for name in ("upstream", "checkout", "state"))
    upstream.mkdir()
    state.mkdir()
    command(upstream, "git", "init", "--initial-branch=main")
    command(upstream, "git", "config", "user.name", "Deploy Tests")
    command(upstream, "git", "config", "user.email", "deploy@example.test")
    shutil.copyfile(ROOT / "compose.yml", upstream / "compose.yml")
    (upstream / "scripts").mkdir()
    socket_unit = Path("scripts/secret-santa-backend-deploy.socket")
    shutil.copyfile(ROOT / socket_unit, upstream / socket_unit)
    (upstream / "Dockerfile").write_text(f"FROM {deploy_image}\n")
    command(upstream, "git", "add", ".")
    command(upstream, "git", "commit", "-m", "Начальная версия")
    sha = command(upstream, "git", "rev-parse", "HEAD")
    command(tmp_path, "git", "clone", str(upstream), str(checkout))

    (checkout / "compose.override.yaml").write_text(OVERRIDE.format(network=shared_network))
    (checkout / ".git/info/exclude").write_text("/compose.override.yaml\n/.env\n")
    (checkout / ".env").write_text(
        f"BACKEND_IMAGE={deploy_image}\nTOKEN_BOT_CLIENT_SECRET={'b' * 40}\nTOKEN_BACKEND_CLIENT_SECRET={'a' * 40}\n"
    )
    server = DeployServer(project, shared_network, upstream, checkout, state, sha)
    command(tmp_path, "docker", "network", "create", shared_network)
    try:
        server.compose("up", "--detach", "--no-build", "--wait", "--wait-timeout", "65")
        server.sql("INSERT INTO users (login) VALUES ('preserved-user')")
        yield server
    finally:
        server.compose("down", "--volumes", "--remove-orphans")
        command(tmp_path, "docker", "network", "rm", shared_network)
        images = command(tmp_path, "docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", f"{project}-app")
        if images:
            command(tmp_path, "docker", "image", "rm", *images.splitlines())


def test_deploy_switches_apps_without_recreating_database_or_shared_network(deploy_server: DeployServer) -> None:
    # arrange
    server = deploy_server
    original = [server.container(name) for name in ("backend", "token-issuer", "postgres")]
    network = command(server.checkout, "docker", "network", "inspect", "-f", "{{.Id}}", server.shared_network)
    sha = server.commit("CREATE TABLE deployment_test (value text)")

    # act
    code, output = server.deploy(sha)

    # assert
    assert code == 0, output
    assert f"Версия {sha} развёрнута, backend и token-issuer готовы" in output
    backend, issuer, postgres = [server.container(name) for name in ("backend", "token-issuer", "postgres")]
    assert backend != original[0] and issuer != original[1] and postgres == original[2]
    assert server.sql("SELECT version_num FROM alembic_version") == "0008"
    assert server.sql("SELECT login FROM users") == "preserved-user"
    assert command(server.checkout, "docker", "network", "inspect", "-f", "{{.Id}}", server.shared_network) == network
    for container in (backend, issuer):
        state = command(
            server.checkout,
            "docker",
            "inspect",
            "-f",
            "{{.Config.Image}} {{.State.Health.Status}} {{len .HostConfig.PortBindings}}",
            container,
        )
        assert state == f"{server.project}-app:{sha} healthy 0"

    # act
    repeated = server.deploy(sha)
    stale = server.deploy(server.first_sha)

    # assert
    assert repeated[0] == 0 and "уже работает" in repeated[1]
    assert stale[0] == 0 and "Пропущен устаревший SHA" in stale[1]
    assert (server.container("backend"), server.container("token-issuer")) == (backend, issuer)


def test_failed_migration_can_be_retried_without_reverting_database(deploy_server: DeployServer) -> None:
    # arrange
    server = deploy_server
    postgres = server.container("postgres")
    sha = server.commit("INSERT INTO deployment_gate VALUES ('migrated')")

    # act
    code, output = server.deploy(sha)

    # assert
    assert code == 1
    assert "Ошибка деплоя: Миграции Alembic и запуск backend" in output
    assert server.container("postgres") == postgres
    assert server.sql("SELECT version_num FROM alembic_version") == "0007"
    assert server.sql("SELECT login FROM users") == "preserved-user"

    # arrange
    server.sql("CREATE TABLE deployment_gate (value text)")

    # act
    code, output = server.deploy(sha)

    # assert
    assert code == 0, output
    assert server.sql("SELECT value FROM deployment_gate") == "migrated"


def test_rejects_wrong_sha_and_parallel_request_without_restarting_apps(deploy_server: DeployServer) -> None:
    # arrange
    server = deploy_server
    backend = server.container("backend")
    command(server.upstream, "git", "switch", "-c", "candidate")
    candidate = server.commit("SELECT 1")
    command(server.checkout, "git", "fetch", "origin", "candidate")

    # act
    outside = server.deploy(candidate)
    malformed = server.deploy("not-a-sha")
    with (server.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        concurrent = server.deploy(server.first_sha)

    # assert
    assert outside[0] == 1 and "SHA не принадлежит origin/main" in outside[1]
    assert malformed[0] == 1 and "Нужен один полный SHA" in malformed[1]
    assert concurrent[0] == 1 and "Уже выполняется другая операция деплоя" in concurrent[1]
    assert server.container("backend") == backend


def test_rejects_override_that_would_publish_backend_port(deploy_server: DeployServer) -> None:
    # arrange
    server = deploy_server
    backend = server.container("backend")
    override = OVERRIDE.format(network=server.shared_network).replace("ports: !reset []", 'ports: ["8000"]', 1)
    (server.checkout / "compose.override.yaml").write_text(override)
    sha = server.commit("SELECT 1")

    # act
    code, output = server.deploy(sha)

    # assert
    assert code == 1 and "Проверьте внутреннюю сеть, порты и том" in output
    assert server.container("backend") == backend
