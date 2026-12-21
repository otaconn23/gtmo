"""One safe subprocess boundary shared by CLI and desktop adapters."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence, Union

from .platform import PlatformTarget, detect_platform

PathArg = Union[str, Path]


@dataclass(frozen=True, slots=True)
class ProcessResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class ProcessExecutionError(RuntimeError):
    """Base error for a process that could not be run successfully."""


class ProcessLaunchError(ProcessExecutionError):
    pass


class ProcessTimeoutError(ProcessExecutionError):
    pass


class ProcessFailure(ProcessExecutionError):
    def __init__(self, result: ProcessResult):
        self.result = result
        summary = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        super().__init__(f"Command failed ({result.returncode}): {summary}")


class SubprocessRunner:
    """Run argument-vector commands without a shell and normalize output/errors."""

    def __init__(self, target: Optional[PlatformTarget] = None):
        self.target = target or detect_platform()

    def run(
        self,
        argv: Sequence[PathArg],
        *,
        cwd: Optional[PathArg] = None,
        env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None,
        input_text: Optional[str] = None,
        hide_window: bool = True,
        check: bool = False,
    ) -> ProcessResult:
        if isinstance(argv, (str, bytes)) or not argv:
            raise ValueError("argv must be a non-empty sequence of arguments")
        args = tuple(str(part) for part in argv)
        if any(not part for part in args):
            raise ValueError("command arguments cannot be empty")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be greater than zero")

        options = {
            "cwd": str(cwd) if cwd is not None else None,
            "env": dict(env) if env is not None else None,
            "input": input_text,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "shell": False,
            "check": False,
        }
        if self.target.system == "windows" and hide_window:
            options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        try:
            completed = subprocess.run(list(args), **options)
        except subprocess.TimeoutExpired as exc:
            raise ProcessTimeoutError(f"Command timed out after {timeout} seconds: {args[0]}") from exc
        except OSError as exc:
            raise ProcessLaunchError(f"Could not start {args[0]}: {exc}") from exc

        result = ProcessResult(
            argv=args,
            returncode=int(completed.returncode),
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )
        if check and result.returncode != 0:
            raise ProcessFailure(result)
        return result
