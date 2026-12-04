"""Environment interface; LocalEnvironment is NOT a security sandbox.

Process-group handling adapted from mini-swe-agent's environments/local.py.
See THIRD_PARTY_NOTICES.md and licenses/mini-swe-agent.txt.
"""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
from typing import Callable, Protocol

from .observations import ImageObservationChannel


class Environment(Protocol):
    def execute(self, command: str, *, timeout_s: float) -> dict: ...


class FunctionEnvironment:
    """Adapt an existing framework. The callback must enforce its timeout.

    It returns output, returncode, timed_out and truncated. Container lifecycle,
    network controls and SDK installation remain the framework's responsibility.
    For view_image, create ImageObservationChannel inside the execution sandbox,
    inject channel.env into the child, and merge channel.collect() into the result.
    The controller must format image attachments as multimodal model input.
    """

    def __init__(self, execute: Callable[..., dict]):
        self._execute = execute

    def execute(self, command: str, *, timeout_s: float) -> dict:
        return self._execute(command, timeout_s=timeout_s)


class LocalEnvironment:
    """For trusted development commands, or use INSIDE an existing sandbox.

    Each execute starts a new bash process; only filesystem state persists.
    cwd does not prevent commands from accessing other host paths.
    """

    def __init__(self, workspace: str | Path, *, allow_host_execution: bool = False,
                 env: dict[str, str] | None = None, max_output_bytes: int = 16000):
        if not allow_host_execution:
            raise ValueError("LocalEnvironment runs host commands; explicitly enable it for trusted tests")
        if os.name != "posix":
            raise ValueError("LocalEnvironment currently requires a POSIX host")
        if max_output_bytes < 1:
            raise ValueError("max_output_bytes must be positive")
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.env = {"SAC_WORKSPACE": str(self.workspace)} | dict(env or {})
        self.max_output_bytes = max_output_bytes

    def execute(self, command: str, *, timeout_s: float = 60) -> dict:
        with ImageObservationChannel(self.workspace) as channel:
            result = self._execute(command, timeout_s=timeout_s, observation_env=channel.env)
            result.update(channel.collect())
            return result

    def _execute(self, command: str, *, timeout_s: float, observation_env: dict) -> dict:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a nonempty string")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        process = subprocess.Popen(
            ["/bin/bash", "-c", command], cwd=self.workspace,
            env=os.environ | self.env | observation_env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        output = bytearray()
        total = 0

        def drain():
            nonlocal total
            assert process.stdout is not None
            while chunk := process.stdout.read(8192):
                total += len(chunk)
                remaining = self.max_output_bytes - len(output)
                output.extend(chunk[:max(0, remaining)])

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        timed_out = False
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # Also remove background children after a successful shell exit.
            # Deliberately detached sessions require an actual container boundary.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            reader.join(timeout=2)
            if not reader.is_alive():
                process.stdout.close()
        return {
            "output": output.decode("utf-8", errors="replace"),
            "returncode": process.returncode,
            "timed_out": timed_out,
            "truncated": total > self.max_output_bytes,
        }
