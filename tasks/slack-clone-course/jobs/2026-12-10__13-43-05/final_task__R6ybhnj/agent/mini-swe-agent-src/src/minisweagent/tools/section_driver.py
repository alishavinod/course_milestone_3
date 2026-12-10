"""Section driver: walks the agent through the task's own sections, one at a time.

The text of every step is cut from the task description the agent was given; nothing is added to it. A step is
finished with `section-done`, which is refused until the agent has worked on the app and sent it enough requests.
A submit is refused until every step is done, or time or money is nearly used up. Standard library only.
"""

import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from minisweagent.tools import conform

APP = Path("/app")
COMMAND_PATH = Path("/usr/local/bin/section-done")
SOURCE_SUFFIXES = {".py", ".sh", ".html", ".js", ".css", ".txt"}
DONE_REFUSALS_PER_STEP = 3  # then the step is let through, so a step can never trap the agent
SUBMIT_REFUSALS = 15
MIN_REQUESTS, MAX_REQUESTS = 3, 12
PACE_MONEY, PACE_TIME = 2.0, 3.0  # a step may use this many times its fair share of what is left before it is closed
PACE_MIN_MONEY, PACE_MIN_SECONDS = 0.30, 300  # but never less than this, so a short step is not cut at once
REVIEW, REVIEW_CHARS = "Final review", 8500
STEP_CHARS, MAX_STEPS = 8500, 14  # a step must fit the 10,000 character output limit; more steps are merged

# Which task headings make up a step. Headings the task adds later become steps of their own.
STEPS = (
    ("Architecture and resilience", ("Overview", "REST conventions", "Health", "Resilience", "Dependencies", "Prohibited approaches")),
    ("Accounts", ("Auth", "Profiles")),
    ("Workspaces", ("Workspaces",)),
    ("Channels", ("Channels",)),
    ("Messages, threads, reactions", ("Messages, threads, reactions",)),
    ("DMs and files", ("DMs", "Files")),
    ("Search, slash commands, mentions, read state", ("Search, slash commands, mentions, read state",)),
    ("Groups, invitations, roles", ("User groups, invitations, roles",)),
    ("WebSocket and performance", ("WebSocket", "Performance")),
    ("IRC gateway", ("IRC gateway",)),
    ("Web UI", ("UI overview", "Frontend hooks")),
)  # fmt: skip
# Which `conform` areas make up the check of a step (used only when the conform flag is on). The first "Final review"
# part runs every clause; the other review parts keep the request-count rule.
STEP_AREAS = {
    "Architecture and resilience": ("health", "redis"),
    "Accounts": ("auth", "profiles"),
    "Workspaces": ("workspaces",),
    "Channels": ("channels",),
    "Messages, threads, reactions": ("messages",),
    "DMs and files": ("dms", "files"),
    "Search, slash commands, mentions, read state": ("search", "slash", "mentions", "read"),
    "Groups, invitations, roles": ("groups", "invites"),
    "WebSocket and performance": ("ws",),
    "IRC gateway": ("irc",),
    "Web UI": ("spa",),
}
CONFORM_SECONDS = 20
# A check whose fixtures cannot be built yet is only put off while the step that builds those fixtures is still ahead.
DEFER_UNTIL = {"users": "Accounts", "ws": "Workspaces", "members": "Channels", "chans": "Channels"}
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


def _pieces(text, size):
    """Cuts text at line ends into pieces of at most `size` characters (a longer line is cut where it must be)."""
    pieces = [""]
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            pieces.append(line[:size])
            line = line[size:]
        if len(pieces[-1]) + len(line) > size:
            pieces.append("")
        pieces[-1] += line
    return [p.strip() for p in pieces if p.strip()]


def fit_steps(steps):
    """Splits a step too long to show at once, then merges the smallest neighbours while there are too many steps."""
    out = []
    for title, text in steps:
        parts = _pieces(text, STEP_CHARS) if len(text) > STEP_CHARS else [text]
        out += [(title if len(parts) == 1 else f"{title} (part {i} of {len(parts)})", t) for i, t in enumerate(parts, 1)]
    while len(out) > MAX_STEPS:
        size, i = min((len(out[i][1]) + len(out[i + 1][1]), i) for i in range(len(out) - 1))
        if size > STEP_CHARS:
            break
        out[i : i + 2] = [(f"{out[i][0]} + {out[i + 1][0]}", f"{out[i][1]}\n\n{out[i + 1][1]}")]
    return out


def build_steps(task):
    sections = split_task(task)
    steps, used = [], set()
    for title, headings in STEPS:
        found = [h for h in headings if h in sections]
        used.update(headings)
        if found:
            steps.append((title, "\n\n".join(f"### {h}\n\n{sections[h]}" for h in found)))
    steps = fit_steps(steps + [(h, f"### {h}\n\n{t}") for h, t in sections.items() if h not in used | IGNORED])
    if not steps:
        return []
    # the review repeats every section, in parts that fit the harness's 10,000 character output limit
    parts = [[]]
    for _, text in steps:
        if parts[-1] and sum(map(len, parts[-1])) + len(text) > REVIEW_CHARS:
            parts.append([])
        parts[-1].append(text)
    return steps + [(f"{REVIEW} {i} of {len(parts)}", "\n\n".join(p)) for i, p in enumerate(parts, 1)]


def count_rules(text):
    return len(re.findall(r"(?m)^\s*- ", text))


def read_opens():
    """TCP connections accepted in this container so far (one per HTTP request, WebSocket or IRC connection), or None."""
    try:
        rows = [r.split() for r in Path("/proc/net/snmp").read_text().splitlines() if r.startswith("Tcp:")]
        return int(rows[1][rows[0].index("PassiveOpens")])
    except (OSError, ValueError, IndexError):
        return None


def passive_opens():
    return read_opens() or 0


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
    def __init__(self, open_after_seconds, open_after_cost, log_path, use_conform=False):
        self.use_conform = use_conform
        self.open_after, self.open_cost, self.log_path = open_after_seconds, open_after_cost, Path(log_path)
        self.steps, self.index, self.cost = [], 0, lambda: 0.0
        self.started, self.submit_refusals = time.time(), 0
        self.marker, self.counting = "", True

    def begin(self, task, cost):
        """Called once, with the task text and a function that returns the money spent so far."""
        self.steps, self.cost, self.started, self.index = build_steps(task), cost, time.time(), 0
        # a new word every run, so text in the task or in /app cannot pass for `section-done`; the script prints it in
        # two halves, so reading the script does not either
        head, tail = "__SECTION_DONE_", secrets.token_hex(8) + "__"
        self.marker = head + tail
        try:
            COMMAND_PATH.write_text(f"#!/bin/sh\nprintf '%s%s\\n' '{head}' '{tail}'\n")
            COMMAND_PATH.chmod(0o755)
            installed = shutil.which(COMMAND_PATH.name) == str(COMMAND_PATH)
        except OSError:
            installed = False
        if self.steps and not installed:
            self._log("off", reason=f"{COMMAND_PATH} could not be installed")
            self.steps = []
        self.counting = read_opens() is not None
        if self.steps and not self.counting:
            self._log("request count off", reason="/proc/net/snmp cannot be read")
        self._new_step()
        self._log("begin", steps=[t for t, _ in self.steps])

    @property
    def finished(self):
        return self.index >= len(self.steps)

    def _new_step(self):
        self.requests, self.done_refusals, self.state = 0, 0, app_state()
        self.step_at, self.step_cost = time.time(), self.cost()
        left = max(1, len(self.steps) - self.index)
        money = max(0.0, self.open_cost - self.step_cost) / left
        seconds = max(0.0, self.open_after - (self.step_at - self.started)) / left
        self.pace_money, self.pace_seconds = max(PACE_MIN_MONEY, PACE_MONEY * money), max(PACE_MIN_SECONDS, PACE_TIME * seconds)

    def _over_pace(self):
        return (self.cost() - self.step_cost >= self.pace_money) or (time.time() - self.step_at >= self.pace_seconds)

    def intro(self):
        return "" if self.finished else self._show()

    def _needed(self):
        text = self.steps[self.index][1]
        return min(MAX_REQUESTS, max(MIN_REQUESTS, count_rules(text)))

    def _left(self):
        steps = max(1, len(self.steps) - self.index)
        minutes = max(0.0, (self.open_after - (time.time() - self.started)) / 60)
        money = max(0.0, self.open_cost - self.cost())
        return f"about {minutes / steps:.0f} minutes and ${money / steps:.2f} for this step"

    def _show(self):
        title, text = self.steps[self.index]
        n = len(self.steps)
        if title.startswith(REVIEW):
            job = (
                "The sections below are repeated from earlier steps. Re-test each rule against the running app with real requests, "
                "including the error cases, and fix what is wrong or missing."
            )
        else:
            job = (
                "Build every rule of this section, then test each one with real requests, including its error cases "
                "and from different nodes. Keep what already works."
            )
        areas = self._conform_areas()
        if areas is None:
            gate = f"When it works, run `section-done` (it asks for at least {self._needed()} requests to the app in this step). "
        else:
            count = len([c for c in conform.CHECKS if not areas or c[0] in areas])
            what = "every check" if not areas else f"this step's {count} check(s)"
            run_it = "conform" if not areas else "conform " + " ".join(f"--area {a}" for a in areas)
            gate = (
                f"When it works, run `section-done`: it runs `conform` on {what} and needs them all to pass. "
                f"Run `{run_it}` yourself first and fix what it lists. "
            )
        return (
            f"STEP {self.index + 1} of {n}: {title}\n{job}\n"
            f"{gate}You have {self._left()}.\n\n{text}"
        )

    def _conform_areas(self):
        """None: this step uses the request-count rule. () : every conform check. Otherwise the areas of the step."""
        if not self.use_conform or self.finished:
            return None
        title = self.steps[self.index][0]
        if title in STEP_AREAS:
            return STEP_AREAS[title]
        if title.startswith(f"{REVIEW} 1 of"):
            return ()
        return None

    def observe(self, opened):
        """Called after every command with the number of connections it made."""
        self.requests += max(0, opened)

    def rewrite(self, output):
        """Replaces the marker that `section-done` prints with the answer."""
        if not self.marker or self.marker not in output.get("output", ""):
            if self.steps and not self.finished and not self._out_of_budget() and self._over_pace():
                title = self.steps[self.index][0]
                self._log("step closed", step=title, spent=round(self.cost() - self.step_cost, 3), seconds=round(time.time() - self.step_at))
                output["output"] = (
                    output.get("output", "") + f"\n\nSTEP CLOSED: step {self.index + 1} ({title}) used more than its share of the time and "
                    "money, so the next step starts now. What is still failing in it comes back in the final review. Do not return to it "
                    "until then.\n\n" + self._advance().replace("section-done accepted.", "", 1).lstrip()
                )
            return
        output["output"] = output["output"].replace(self.marker, self.done(), 1).replace(self.marker, "")

    def done(self):
        if not self.steps or self.finished:
            return "All steps are done. Submit when you are ready."
        areas = self._conform_areas()
        if areas is not None:
            try:
                return self._done_with_conform(areas)
            except Exception as e:  # a fault in the checker must never trap the agent: use the request-count rule
                self._log("conform error", step=self.steps[self.index][0], error=f"{type(e).__name__}: {e}")
        title = self.steps[self.index][0]
        changed, needed = app_state() != self.state, self._needed()
        required = needed if changed else 2 * needed
        if self.counting and self.requests < required and self.done_refusals < DONE_REFUSALS_PER_STEP and not self._out_of_budget():
            self.done_refusals += 1
            self._log("done refused", step=title, requests=self.requests, required=required, changed=changed)
            why = "" if changed else " You also have not changed any file in /app during this step, so test more."
            return (
                f"section-done REFUSED for step {self.index + 1} ({title}): the app has received {self.requests} "
                f"request(s) in this step, at least {required} are needed.{why} Test every rule of the section, fix "
                "what fails, then run section-done again."
            )
        self._log("done", step=title, requests=self.requests, required=required, changed=changed, refusals=self.done_refusals)
        self.index += 1
        self._new_step()
        if self.finished:
            return "section-done accepted. All steps are done. Check that the cluster starts cleanly, then submit."
        return "section-done accepted.\n\n" + self._show()

    def _advance(self):
        self.index += 1
        self._new_step()
        if self.finished:
            return "section-done accepted. All steps are done. Check that the cluster starts cleanly, then submit."
        return "section-done accepted.\n\n" + self._show()

    def _done_with_conform(self, areas):
        title = self.steps[self.index][0]
        full = not areas
        res = conform.run(areas=list(areas), budget=CONFORM_SECONDS)
        conform.record(res, "full" if full else "step")
        bad, deferred = conform.failing_of(res)
        order = [t for t, _ in self.steps]

        def due(r):  # must this step already provide what the check needs?
            owner = DEFER_UNTIL.get(r.get("stage"))
            return full or owner not in order or self.index >= order.index(owner)

        blocked = [r for r in deferred if due(r)]
        deferred = [r for r in deferred if r not in blocked]
        down = bool(res.get("unreachable"))
        ids = [r["id"] for r in bad + blocked]
        if (down or bad or blocked) and self.done_refusals < DONE_REFUSALS_PER_STEP and not self._out_of_budget():
            self.done_refusals += 1
            self._log("done refused", step=title, conform=f"{res['passed']}/{res['total']}", failing=ids, unreachable=down)
            head = f"section-done REFUSED for step {self.index + 1} ({title}): "
            if down:
                return head + (f"the app does not answer on port(s) {res['unreachable']}. Start the cluster, test this step, then run "
                               "section-done again.")
            lines = [head + f"conform ran {res['total']} check(s) for this step and {len(bad) + len(blocked)} cannot pass yet:"]
            for r in bad[:4]:
                lines.append(f"  [{r['id']}] {r['text'][:170]}")
                lines.append(f"      why: {r['why'][:260]}")
                if r.get("req"):
                    lines.append(f"      request: {r['req'][:170]}")
            if len(bad) > 4:
                lines.append(f"  ... and {len(bad) - 4} more: run `conform{'' if full else ' ' + ' '.join('--area ' + a for a in areas)} --all`.")
            if blocked:
                why = blocked[0]["why"].replace("cannot run yet: ", "")[:300]
                lines.append(f"  {len(blocked)} check(s) could not run ({', '.join(r['id'] for r in blocked[:8])}) because {why}")
            if deferred:
                lines.append(f"  ({len(deferred)} more check(s) of this step need features of later steps; they are re-checked in the final review.)")
            lines.append(f"Fix these, test, then run section-done again ({DONE_REFUSALS_PER_STEP - self.done_refusals} refusal(s) left for this step).")
            return "\n".join(lines)
        self._log("done", step=title, conform=f"{res['passed']}/{res['total']}", failing=ids, deferred=len(deferred),
                  refusals=self.done_refusals, unreachable=down)
        refusals = self.done_refusals
        msg = self._advance()
        if bad or blocked or down:
            what = "the app not answering" if down and not ids else f"{len(ids)} failing check(s): {', '.join(ids[:8])}"
            return f"(section-done let this step through after {refusals} refusals with {what}; fix them in the final review.)\n" + msg
        return msg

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
            self._log("submit refused", step=self.steps[self.index][0])
            left = [t for t, _ in self.steps[self.index :]]
            return (
                f"SUBMIT REFUSED: {len(left)} of {len(self.steps)} steps are not done ({', '.join(left)}). "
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