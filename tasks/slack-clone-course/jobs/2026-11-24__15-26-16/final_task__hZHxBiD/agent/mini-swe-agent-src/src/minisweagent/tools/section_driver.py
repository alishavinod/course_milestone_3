"""Section driver: walks the agent through the task's own sections, one at a time.

The text of every step is cut from the task description the agent was given; nothing is added to it. A step is
finished with `section-done`, which is refused until the agent has worked on the app and sent it enough requests.
A submit is refused until every step is done, or time or money is nearly used up. Standard library only.
"""

import json
import os
import re
import time
from pathlib import Path

APP = Path("/app")
COMMAND_PATH = Path("/usr/local/bin/section-done")
MARKER = "__SECTION_DONE_REQUESTED__"
SOURCE_SUFFIXES = {".py", ".sh", ".html", ".js", ".css", ".txt"}
DONE_REFUSALS_PER_STEP = 3  # then the step is let through, so a step can never trap the agent
SUBMIT_REFUSALS = 15
MIN_REQUESTS, MAX_REQUESTS = 3, 12
CONVENTIONS, EVENTS_HEADING, EVENTS_START = "REST conventions", "WebSocket", "- Durable per-channel broadcast frames"
CLIENT_HINT = (
    "Test with standard clients, not with parsers you write yourself: /opt/test-venv/bin/python has `requests`, "
    "`websockets` and `playwright` (PLAYWRIGHT_BROWSERS_PATH=/ms-playwright). Use Playwright for the web page."
)

# Which task headings make up a step. Headings the task adds later become steps of their own.
STEPS = (
    ("Architecture and resilience", ("Overview", "REST conventions", "Health", "Resilience", "Dependencies", "Prohibited approaches"), "L"),
    ("Accounts", ("Auth", "Profiles"), "C"),
    ("Workspaces", ("Workspaces",), "C"),
    ("Channels", ("Channels",), "C"),
    ("WebSocket and performance", ("WebSocket", "Performance"), ""),
    ("Messages, threads, reactions", ("Messages, threads, reactions",), "CE"),
    ("DMs and files", ("DMs", "Files"), "C"),
    ("Search, slash commands, mentions, read state", ("Search, slash commands, mentions, read state",), "CE"),
    ("Groups, invitations, roles", ("User groups, invitations, roles",), "C"),
    ("IRC gateway", ("IRC gateway",), ""),
    ("Web UI", ("UI overview", "Frontend hooks"), ""),
)  # the last field: what is repeated with the step, C = REST conventions, E = the list of WebSocket events,
# L = reviewed last and without the Overview, because it needs everything else
IGNORED = {
    "Caution and instructions to the LLM agent", "Caveats of mini-swe-agent (the harness you run in)",
    "Specs and existing code", "Process management — never kill by name", "Finish and verify before submitting",
    "API contract",
}  # fmt: skip


def split_task(task):
    """Returns {heading: text} in task order. The Overview's UI paragraph becomes 'UI overview'."""
    sections = {}
    for part in re.split(r"(?m)^(?=#{2,3} )", task):
        match = re.match(r"#{2,3} (.+)\n", part)
        if match:
            sections[match[1].strip()] = part[match.end() :].strip()
    paragraphs = sections.get("Overview", "").split("\n\n")
    ui = [p for p in paragraphs if p.startswith("The UI is graded")]
    if ui:
        sections["Overview"] = "\n\n".join(p for p in paragraphs if p not in ui)
        sections["UI overview"] = "\n\n".join(ui)
    return {k: v for k, v in sections.items() if v}


def build_steps(task):
    """Every group of sections becomes a build step and, usually right after it, a review step."""
    sections = split_task(task)
    groups, used = [], set()
    for title, headings, repeat in STEPS:
        used.update(headings)
        found = [h for h in headings if h in sections]
        if found:
            groups.append((title, found, repeat))
    groups += [(h, [h], "") for h in sections if h not in used | IGNORED]
    events = [x for x in sections.get(EVENTS_HEADING, "").split("\n") if x.startswith(EVENTS_START)]
    steps, last = [], []
    for title, headings, repeat in groups:
        text = "\n\n".join(f"### {h}\n\n{sections[h]}" for h in headings)
        extra = ""
        if "C" in repeat and CONVENTIONS in sections:
            extra += f"\n\n### Also applies here: {CONVENTIONS}\n\n{sections[CONVENTIONS]}"
        if "E" in repeat and events:
            extra += "\n\n### Also applies here: WebSocket events\n\n" + events[0]
        steps.append({"title": title, "kind": "build", "text": text + extra, "rules": count_rules(text)})
        if "L" in repeat:
            text = "\n\n".join(f"### {h}\n\n{sections[h]}" for h in headings if h != "Overview")
        numbered, n = number_rules(text)
        (last if "L" in repeat else steps).append({"title": title, "kind": "review", "text": numbered + extra, "rules": n})
    return steps + last


def number_rules(text):
    """Puts `RULE n` in front of every bullet and every plain paragraph."""
    n, out = 0, []
    for line in text.split("\n"):
        if line.startswith("- "):
            n += 1
            line = f"RULE {n}: {line[2:]}"
        elif line.strip() and not line.startswith(("#", " ")):
            n += 1
            line = f"RULE {n}: {line}"
        out.append(line)
    return "\n".join(out), n


def count_rules(text):
    return len(re.findall(r"(?m)^\s*- ", text))


def passive_opens():
    """TCP connections accepted in this container so far (one per HTTP request, WebSocket or IRC connection)."""
    try:
        rows = [r.split() for r in Path("/proc/net/snmp").read_text().splitlines() if r.startswith("Tcp:")]
        return int(rows[1][rows[0].index("PassiveOpens")])
    except (OSError, ValueError, IndexError):
        return 0


def app_state():
    """Changes when a source file under /app changes."""
    state = {}
    for root, dirs, files in os.walk(APP):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", "node_modules", "venv", ".venv", ".git", "data"}]
        for name in files:
            path = Path(root, name)
            if path.suffix in SOURCE_SUFFIXES:
                try:
                    stat = path.stat()
                    state[str(path)] = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    pass
    return state


class SectionDriver:
    def __init__(self, open_after_seconds, open_after_cost, log_path):
        self.open_after, self.open_cost, self.log_path = open_after_seconds, open_after_cost, Path(log_path)
        self.steps, self.index, self.cost = [], 0, lambda: 0.0
        self.started, self.submit_refusals = time.time(), 0

    def begin(self, task, cost):
        """Called once, with the task text and a function that returns the money spent so far."""
        self.steps, self.cost, self.started, self.index = build_steps(task), cost, time.time(), 0
        self._new_step()
        self._log("begin", steps=[f"{x['title']} ({x['kind']})" for x in self.steps])
        try:
            COMMAND_PATH.write_text(f"#!/bin/sh\necho {MARKER}\n")
            COMMAND_PATH.chmod(0o755)
        except OSError:
            pass

    @property
    def finished(self):
        return self.index >= len(self.steps)

    def _new_step(self):
        self.requests, self.done_refusals, self.state, self.results = 0, 0, app_state(), {}

    def intro(self):
        return "" if self.finished else self._show()

    def _name(self):
        step = self.steps[self.index]
        return step["title"] if step["kind"] == "build" else f"Review of {step['title']}"

    def _needed(self):
        return min(MAX_REQUESTS, max(MIN_REQUESTS, self.steps[self.index]["rules"]))

    def _open_rules(self):
        """Rules of a review step that have no PASS yet, or whose last result is FAIL."""
        step = self.steps[self.index]
        if step["kind"] == "build":
            return []
        return [n for n in range(1, step["rules"] + 1) if self.results.get(n) != "PASS"]

    def _left(self):
        steps = max(1, len(self.steps) - self.index)
        minutes = max(0.0, (self.open_after - (time.time() - self.started)) / 60)
        money = max(0.0, self.open_cost - self.cost())
        return f"about {minutes / steps:.0f} minutes and ${money / steps:.2f} for this step"

    def _show(self):
        step = self.steps[self.index]
        if step["kind"] == "build":
            job = (
                "Build every rule of this section, then test each one with real requests, including its error cases "
                f"and from different nodes. Keep what already works.\n{CLIENT_HINT}\nWhen it works, run `section-done` "
                f"(it asks for at least {self._needed()} requests to the app in this step)."
            )
        else:
            job = (
                "These rules are built. Check each one again as a strict grader would: a rule often holds "
                "several requirements, so check every sentence, the exact status codes, and the exact JSON keys, types "
                "and values. Write a test script that prints `RULE n PASS` or `RULE n FAIL` for every rule from what "
                f"the running app really answers.\n{CLIENT_HINT}\nFix what fails and run the script again. Then run "
                f"`section-done`: it asks for a `RULE n PASS` for each of the {step['rules']} rules and at least "
                f"{self._needed()} requests to the app."
            )
        return (
            f"STEP {self.index + 1} of {len(self.steps)}: {self._name()}\n{job}\n"
            f"You have {self._left()}.\n\n{step['text']}"
        )

    def observe(self, opened, output):
        """Called after every command with the number of connections it made and what it printed."""
        self.requests += max(0, opened)
        if not self.finished and self.steps[self.index]["kind"] == "review":
            for n, result in re.findall(r"\bRULE (\d+):? (PASS|FAIL)\b", output):
                self.results[int(n)] = result

    def rewrite(self, output):
        """Replaces the marker that `section-done` prints with the answer."""
        if MARKER not in output.get("output", ""):
            return
        output["output"] = output["output"].replace(MARKER, self.done(), 1).replace(MARKER, "")

    def done(self):
        if not self.steps or self.finished:
            return "All steps are done. Submit when you are ready."
        name = self._name()
        changed, needed, open_rules = app_state() != self.state, self._needed(), self._open_rules()
        build = self.steps[self.index]["kind"] == "build"
        required = needed if changed or not build else 2 * needed
        facts = {"requests": self.requests, "required": required, "changed": changed, "open_rules": open_rules}
        if self._out_of_budget():
            self._log("budget used", step=name, **facts)
            return "Time or money is nearly used up. Make sure the cluster starts cleanly, then submit now."
        if (self.requests < required or open_rules) and self.done_refusals < DONE_REFUSALS_PER_STEP:
            self.done_refusals += 1
            self._log("done refused", step=name, **facts)
            why = []
            if self.requests < required:
                why.append(f"the app has received {self.requests} request(s) in this step, at least {required} are needed")
            if open_rules:
                why.append(f"no `RULE n PASS` from a test yet for rule(s) {', '.join(map(str, open_rules))}")
            return (
                f"section-done REFUSED for step {self.index + 1} ({name}): {'; '.join(why)}. Test every rule of the "
                "section against the running app, fix what fails, then run section-done again."
            )
        self._log("done", step=name, refusals=self.done_refusals, **facts)
        self.index += 1
        self._new_step()
        if self.finished:
            return "section-done accepted. All steps are done. Check that the cluster starts cleanly, then submit."
        return "section-done accepted.\n\n" + self._show()

    def _out_of_budget(self):
        return time.time() - self.started >= self.open_after or self.cost() >= self.open_cost

    def check_submit(self):
        """Returns None to allow the submit, or the text to show the agent."""
        if not self.steps or self.finished:
            reason = "all steps done"
        elif self._out_of_budget():
            reason = "time or money"
        elif self.submit_refusals >= SUBMIT_REFUSALS:
            reason = "refusal limit"
        else:
            self.submit_refusals += 1
            self._log("submit refused", step=self._name())
            left = len(self.steps) - self.index
            return (
                f"SUBMIT REFUSED: {left} of {len(self.steps)} steps are not done. "
                f"Nothing was submitted. Go on with this step.\n\n{self._show()}"
            )
        self._log("submit allowed", reason=reason)
        return None

    def _log(self, event, **more):
        if self.log_path.parent.is_dir():
            row = {"event": event, "elapsed": round(time.time() - self.started), "cost": round(self.cost(), 4)}
            try:
                with self.log_path.open("a") as f:
                    f.write(json.dumps(row | more) + "\n")
            except OSError:
                pass
