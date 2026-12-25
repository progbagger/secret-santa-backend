import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/deploy.py"
SHA = "a" * 40


@pytest.mark.parametrize("command", ["", "bash", "deploy abc", f"deploy\t{SHA}", f"deploy {SHA} other-project"])
def test_forced_ssh_command_requires_one_full_sha(command: str) -> None:
    # arrange
    environment = os.environ | {"SSH_ORIGINAL_COMMAND": command}

    # act
    result = subprocess.run(
        [sys.executable, "-I", SCRIPT, "request"], env=environment, capture_output=True, text=True, timeout=5
    )

    # assert
    assert result.returncode == 1
    assert result.stderr.strip() == "SSH-ключ разрешает только deploy с полным SHA"
