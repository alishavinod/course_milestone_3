import json
import os
import platform
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from minisweagent.exceptions import Submitted
from minisweagent.tools import conform, ratchet
from minisweagent.tools.app_coverage import Coverage
from minisweagent.tools.independent_reviewer import IndependentReviewer
from minisweagent.tools.section_driver import SectionDriver, passive_opens
from minisweagent.utils.serialize import recursive_merge


class LocalEnvironmentConfig(BaseModel):
    cwd: str = ""
    env: dict[str, str] = {}
    timeout: int = 30
    app_coverage: bool = False
    """Report which routes and UI hooks the app serves, every few commands and through `app-coverage`."""
    app_coverage_every: int = 8
    app_coverage_log_path: str = "/logs/agent/app_coverage.jsonl"
    restart_app: bool = False
    """Tell the agent about the `restart-app` command (Jessica's improvement; the command itself is always installed)."""
    conform: bool = False
    """Give the agent the `conform` contract checker, and refuse a submit below the pass-rate gate. With `section_driver`
    on, `section-done` also runs the checker on the step's clauses."""
    conform_log_path: str = "/logs/agent/conform.jsonl"
    conform_open_after_cost: float = 2.6
    """The `conform` and `ratchet` submit gates let a submit through once this much money is spent."""
    ratchet: bool = False
    """Keep a snapshot of the best /app that `conform` has scored, warn about regressions, add `ratchet-restore`.
    Needs `conform: true`. False = baseline behaviour."""
    section_driver: bool = False
    """Walk the agent through the task's sections one at a time, and refuse a submit until all are done."""
    section_driver_open_after_seconds: int = 2520
    section_driver_open_after_cost: float = 2.6
    section_driver_log_path: str = "/logs/agent/section_driver.jsonl"
    independent_reviewer: bool = False
    """Have the same model review the app in new conversations when the agent submits."""
    independent_reviewer_open_after_seconds: int = 2520
    independent_reviewer_open_after_cost: float = 2.6
    independent_reviewer_log_path: str = "/logs/agent/independent_reviewer.jsonl"


# The paths and ports `conform` tests. If the task text lacks any of them, the task is not the one `conform` was written for.
CONFORM_ANCHORS = ("/api/health", "/api/auth/register", "/api/workspaces", "/api/channels", "/api/messages", "/api/dms",
                   "/api/search", "6667", "8000", "8001", "8002")


class LocalEnvironment:
    def __init__(self, *, config_class: type = LocalEnvironmentConfig, **kwargs):
        """This class executes bash commands directly on the local machine."""
        self.config = config_class(**kwargs)
        self._conform_on, self._cost = self.config.conform, lambda: 0.0
        self._coverage = (
            Coverage(self.config.app_coverage_every, self.config.app_coverage_log_path)
            if self.config.app_coverage
            else None
        )
        self._driver = (
            SectionDriver(
                self.config.section_driver_open_after_seconds,
                self.config.section_driver_open_after_cost,
                self.config.section_driver_log_path,
                use_conform=self.config.conform,
            )
            if self.config.section_driver
            else None
        )
        self._reviewer = (
            IndependentReviewer(
                self.config.independent_reviewer_open_after_seconds,
                self.config.independent_reviewer_open_after_cost,
                self.config.independent_reviewer_log_path,
            )
            if self.config.independent_reviewer
            else None
        )

    def on_task(self, task: str, cost, ask) -> None:
        """Called by the agent before the first message: the task text, the money spent, and a way to ask the model separately."""
        self._cost = cost
        self._conform_on = self.config.conform and all(a in task for a in CONFORM_ANCHORS)
        if self.config.conform and not self._conform_on:
            missing = [a for a in CONFORM_ANCHORS if a not in task]
            with suppress(OSError), Path(self.config.conform_log_path).open("a") as log:
                log.write(json.dumps({"event": "off: task does not fit", "missing": missing}) + "\n")
        if self._conform_on:
            conform.LOG_PATH = Path(self.config.conform_log_path)
            conform.install()
            if self.config.ratchet:
                ratchet.turn_on()
                ratchet.install()
        if self._driver:
            self._driver.use_conform = self._conform_on
            self._driver.begin(task, cost)
        if self._reviewer:
            self._reviewer.begin(task, cost, ask)

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict[str, Any]:
        """Execute a command in the local environment and return the result as a dict."""
        command = action.get("command", "")
        cwd = cwd or self.config.cwd or os.getcwd()
        opened = passive_opens() if self._driver else 0
        try:
            result = _run(command, cwd, os.environ | self.config.env, timeout or self.config.timeout)
            output = {"output": result.stdout, "returncode": result.returncode, "exception_info": ""}
        except Exception as e:
            raw_output = getattr(e, "output", None)
            raw_output = (
                raw_output.decode("utf-8", errors="replace") if isinstance(raw_output, bytes) else (raw_output or "")
            )
            output = {
                "output": raw_output,
                "returncode": -1,
                "exception_info": f"An error occurred while executing the command: {e}",
                "extra": {"exception_type": type(e).__name__, "exception": str(e)},
            }
        if self._driver:
            self._driver.observe(passive_opens() - opened)
            self._driver.rewrite(output)
        self._check_finished(output)
        if self._coverage:
            output["output"] += self._coverage.after_command()
        return output

    def _check_finished(self, output: dict):
        """Raises Submitted if the output indicates task completion."""
        lines = output.get("output", "").lstrip().splitlines(keepends=True)
        if lines and lines[0].strip() == "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" and output["returncode"] == 0:
            refusal = self._driver.check_submit() if self._driver else None
            refusal = refusal or (self._reviewer.check_submit() if self._reviewer else None)
            gated = self._conform_on and self._cost() < self.config.conform_open_after_cost
            refusal = refusal or (conform.check_submit({"MSWEA_CONFORM": "1"}) if gated else None)
            if not refusal and gated and self.config.ratchet:
                st = conform.load()
                refusal = ratchet.check_submit(st.get("passed") if st.get("total") else None, conform._elapsed_min(), conform.ALLOW_AFTER_MIN)
            if refusal:
                output["output"], output["returncode"] = refusal, 1
                return
            submission = "".join(lines[1:])
            raise Submitted(
                {
                    "role": "exit",
                    "content": submission,
                    "extra": {"exit_status": "Submitted", "submission": submission},
                }
            )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        tool_vars = {"section_driver_intro": self._driver.intro()} if self._driver else {}
        return recursive_merge(self.config.model_dump(), platform.uname()._asdict(), os.environ, tool_vars, kwargs)

    def serialize(self) -> dict:
        return {
            "info": {
                "config": {
                    "environment": self.config.model_dump(mode="json"),
                    "environment_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                }
            }
        }


def _run(command: str, cwd: str, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Like subprocess.run, but kills the whole process group on timeout so no children are orphaned."""
    process = subprocess.Popen(
        command,
        shell=True,
        text=True,
        cwd=cwd,
        env=env,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=os.name == "posix",
    )
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL) if os.name == "posix" else process.kill()
        stdout, _ = process.communicate()
        raise subprocess.TimeoutExpired(command, timeout, output=stdout)
    return subprocess.CompletedProcess(command, process.returncode, stdout=stdout)