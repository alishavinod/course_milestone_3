# Milestone 3 report

- Name(s): Alisha Vinod, Jessica Marie Pinto
- UNI(s): av3311, jp4908

## 1. Implementation

Each improvement has its own on/off switch in the agent's yaml. With all switches off, the agent and its prompt are
exactly the baseline.

### Improvement 1: section driver + `conform` + ratchet

**Type:** specialized tool + memory

- **What it is:**
  - **`conform` (specialized tool):** a command built into the agent that reports which parts of the task the app
    does not do yet.
    - It does not only check whether an endpoint exists. It sends real requests to all three nodes, the WebSocket
      and IRC, and checks the replies against 69 rules from the task.
    - For each failure it shows the request, the response, and a `grep` that points to the likely faulty handler.
  - **Section driver and ratchet (memory):** the agent code keeps track of what is done and what is left, so the
    agent does not have to remember it in its own context.
    - **Section driver:** splits the task into its own sections and gives the agent one at a time. It records which
      are done and which are left. The agent runs `section-done` to move on, and cannot submit until every section
      is done.
    - **Ratchet:** remembers the best version of the app that `conform` has scored. If a later change breaks things,
      it warns the agent, who can restore that version with `ratchet-restore`.
  - **Where:** the agent's code in `mini-swe-agent/`. The new commands are in `tools/`. `environments/local.py`
    checks each command's output (`section-done`, submit) and adds the next step. All three are described in the
    agent's prompt.
- **Why/how it is new:**
  - The memory is kept by the agent's code rather than in a notes file the agent writes, so the agent cannot forget
    or skip it.
  - Combining memory with the tool means a step is only marked done when `conform` passes that step's rules.
  - None of the three contains app code. They only check behaviour the task already asks for.

### Improvement 2: independent reviewer

**Type:** own idea

- **What it is:** when the agent submits, the same model reviews the app in new, empty conversations that see only
  the task text: not the code and not the agent's conversation.
  - Each reviewer writes tests for the rules in its sections, and the harness runs them against the live app.
  - A second, empty conversation judges whether each failure is really required by the task.
  - The remaining failures go back to the agent, and the submit is refused.
- **Why/how it is new:**
  - The agent's own tests come from its own reading of the task, so they share its blind spots. The reviewer only
    knows what the task promises, so it tests the app the way a grader would.
  - It is not a tool the agent decides to call. It is built into the submit step, so it always runs.

## 2. Experiments

Check results are scores on our merged check suite (/345).

We also ran our specs and checks from earlier milestones with these improvements, but we did not find a satisfactory
improvement in performance, price, or processing time, so we left them out of our final setup and of the table below.

| Setting | Repeat | Job folder | Check results | Cost | Ran checks (times) | Submitted with failures? | Problems |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline | 1 | `2026-11-19__16-41-19--baseline_run(1)` | 124/345 | $0.12 | ~15 own curl tests | Yes | Submitted after 3 minutes with most features missing |
| Baseline | 2 | `2026-11-30__07-55-54--baseline_run(2)` | 136/345 | $0.07 | ~9 own curl tests | Yes | Submitted after 3 minutes with most features missing |
| Improvement 1 only | 1 | `2026-12-02__18-59-20_driver_conform_ratchet(1)` | 297/345 | $3.03 | `conform` 80, `section-done` 14 | No failures shown by `conform` (69/69); 297/345 on the merged suite | None |
| Improvement 1 only | 2 | `2026-12-02__21-14-43_driver_conform_ratchet(2)` | 273/345 | $3.01 | `conform` 83, `section-done` 8 | Did not submit | Spent 15 min and $1.40 on one WebSocket speed check, then ran out of money; IRC and Web UI never built |
| Improvement 2 only | 1 | `2026-12-02__22-11-25_reviewer_only(1)` | 257/345 | $2.11 | reviewer 10 rounds | Yes (43 open findings) | Reviewer let the submit through at the time or money limit |
| Improvement 2 only | 2 | `2026-12-03__00-09-22_reviewer_only(2)` | 193/345 | $1.06 | reviewer 11 rounds | Yes (14 open findings) | Slow model (about 24 s per call); out of time with money left |
| All improvements | 1 | `2026-12-03__14-04-40_all(1)` | 233/345 | $3.00 | `conform` 79, `section-done` 8 (+1 refused) | Did not submit | Spent $1.37 on one read-state check, then ran out of money at 19 min; WebSocket, IRC, Web UI and reviewer never reached |
| All improvements | 2 | `2026-12-03__14-47-42_all(2)` | 305/345 | $2.68 | `conform` 72, `section-done` 14, reviewer 2 rounds | Yes (25 open reviewer findings; `conform` 69/69) | None; all steps done by $1.93 |

## 3. Analysis

All scores below are on the merged suite (/345).

### Improvement 1

We compared baseline runs 1 and 2 with improvement 1 only, runs 1 and 2.

| Setting | Run 1 | Run 2 | Average | Gap between repeats |
| --- | --- | --- | --- | --- |
| Baseline | 124 | 136 | 130 | 12 |
| Improvement 1 only | 297 | 273 | 285 | 24 |

**How consistent:** the two runs were 24 points apart, but even the lower one (273) beat the better baseline by 137
points, far more than the baselines differed from each other (12).

1. **Does it help?** Yes, a lot. Our score more than doubled, from an average of 130 to 285. Both of our
   improvement 1 runs (297 and 273) beat both baselines (124 and 136).
2. **Did the agent use it?** Yes, all the time.
   - It ran `conform` 80 and 83 times.
   - In run 1 it finished all 14 driver steps with `section-done`, and its final full `conform` run passed 69/69.
     In run 2 it got through 8 steps.
   - Ratchet saved the best version twice in run 1 (68/69, then 69/69). The agent never needed `ratchet-restore`.
3. **Why or why not?**
   - Without our tools, the agent stopped far too early. In both baseline runs it submitted after about 3 minutes
     and $0.10, with most features missing.
   - The driver stops this: the agent cannot submit until it has worked through every section of the task.
   - `conform` gave it an exact, outside check after each change, so it fixed real failures instead of guessing.
   - The weakness we saw is money. With only $3, one hard step can use most of it. In run 2 the agent spent
     15 minutes and $1.40 on a single WebSocket speed check, ran out of money, and never built IRC or the Web UI.
     That is why run 2 (273) scored lower than run 1 (297).

### Improvement 2

We compared baseline runs 1 and 2 with improvement 2 only, runs 1 and 2.

| Setting | Run 1 | Run 2 | Average | Gap between repeats |
| --- | --- | --- | --- | --- |
| Baseline | 124 | 136 | 130 | 12 |
| Improvement 2 only | 257 | 193 | 225 | 64 |

**How consistent:** less consistent than improvement 1. The runs were 64 points apart, mostly because the model was
much slower in run 2 (below). Still, the lower run (193) beat the better baseline by 57 points.

1. **Does it help?** Yes, though less steadily than improvement 1. Our score rose from an average of 130 to 225.
   Both runs (257 and 193) beat both baselines, but they differed a lot from each other.
2. **Did the agent use it?** Yes. The agent cannot skip it, because it runs at every submit.
   - It refused 10 and 11 submits, and each time the agent went back to fixing what it was given.
   - The open findings fell from 155 to a low of 34 (43 at submit) in run 1, and from 142 to a low of 13 (14 at submit) in run 2.
   - The judge threw out 29 of 270 and 21 of 206 failures as not required by the task, so the agent was not sent
     after mistakes in the reviewer's own tests.
3. **Why or why not?**
   - Like the driver, the reviewer stops the early submit. Each refusal sends the agent back with concrete failing
     requests.
   - We saw three weaknesses:
     - It only starts at the first submit, so the agent builds without outside feedback until then.
     - In run 2 the model was slow (about 24 seconds per call), so the run ran out of time with money left. That
       explains its lower score.
     - At the time or money limit it lets the submit through with findings still open.

### Do the improvements work well together?

We compared improvement 1 only, improvement 2 only and All, runs 1 and 2 each.

| Setting | Run 1 | Run 2 | Average | Gap between repeats |
| --- | --- | --- | --- | --- |
| Improvement 1 only | 297 | 273 | 285 | 24 |
| Improvement 2 only | 257 | 193 | 225 | 64 |
| All improvements | 233 | 305 | 269 | 72 |

**How consistent:** All was the least consistent setting. Its repeats were 72 points apart: run 2 was our best run,
and run 1 ran out of money before the reviewer could start.

They work well together when the build runs smoothly, but under the $3 limit they compete for money.

- **Our All run 2 was our best run overall, at 305.**
  - The driver and `conform` finished all 14 steps by $1.93.
  - The reviewer then found 37 more problems that `conform` does not test, mostly IRC edge cases and Web UI bugs.
    The agent fixed some of them, down to 25.
  - Ratchet caught a change that broke 4 checks (69 to 65), and the agent fixed them.
  - The IRC and UI part scored 46/61, more than any other run.
- **Our All run 1 shows the problem.** One read-state check cost $1.37, the money ran out at 19 minutes, and the
  reviewer never ran. It scored 233.
- **The reviewer only helps if the driver finishes early enough to leave money for it.** On average All (269) did
  not beat improvement 1 alone (285), but it gave our best single result.

## 4. Replay instructions

- **Files changed or added** (all in `mini-swe-agent/src/minisweagent/` unless noted):
  - **Added:**
    - `tools/section_driver.py`: the section driver and the `section-done` command
    - `tools/conform.py`: the `conform` contract checker
    - `tools/ratchet.py`: the ratchet and the `ratchet-restore` command
    - `tools/independent_reviewer.py`, `tools/review_kit.py`, `tools/clients.py`: the independent reviewer, the
      helpers its tests use, and shared HTTP, WebSocket and IRC clients
    - `tools/__init__.py`
    - `restart_app.py`: the `restart-app` helper that `conform` points the agent to when the app is down. It is
      installed in every setting, but only `conform` mentions it.
    - `tasks/slack-clone-course/scoring/`: our merged check suite (`merged-suite/`) and `score_merged.sh`, which
      gives the scores in this report.
    - `spec-copies/<job folder>/` (at the repo root): the `/spec` the agent got in each run. Our final setup uses no specs
      (see Experiments), so each holds only the empty `.gitkeep` that `milestone-3-specs/` holds.
  - **Changed:**
    - `environments/local.py`: the four switches. It installs the tools, gives them the task text and checks each
      command's output for `section-done` and the submit.
    - `agents/default.py`: passes the task, the money spent so far and a way to ask the model in a separate
      conversation to the environment. The reviewer uses this, and its cost counts toward the run's $3.
    - `models/litellm_model.py`: a plain `complete()` call for the reviewer and the judge.
    - `mini-swe-agent/pyproject.toml`: installs the `restart-app` command.
    - `tasks/slack-clone-course/course-staff-files/final_task/agent_llm_config/mswea-openai-gpt-5.6-luna-no-reasoning.yaml`:
      the four switches, and a prompt paragraph for each tool that only appears when its switch is on.
- **Setup steps:**
  1. Clone the repo (the `main` branch).
  2. Fill in `OPENAI_API_KEY` in `dev.env` at the repo root.
  3. Make sure Docker is running and `uv` is installed, as in the course setup.
  4. Link the spec folder (git does not keep this link, and the run script refuses to start without it):
     ```bash
     cd tasks/slack-clone-course/student-files
     ln -sfn ../course-staff-files/final_task/environment/milestone-specs/milestone-3-specs spec
     ```
  5. Leave `milestone-3-specs/` as it is: empty except for `.gitkeep`. Our final setup uses no specs (see Experiments), so there is no
     `/spec/README.md`. All our improvements are in the agent's code and prompts.
  6. The four switches under `environment:` in the yaml above are all `true` on GitHub, which is our final setup
     (All improvements). Nothing needs to change to replay it. To run another setting, set them as follows:

     | Setting | `section_driver` | `conform` | `ratchet` | `independent_reviewer` |
     | --- | --- | --- | --- | --- |
     | Baseline | false | false | false | false |
     | Improvement 1 only | true | true | true | false |
     | Improvement 2 only | false | false | false | true |
     | All improvements (final) | true | true | true | true |
- **Commands:**
  - Run the agent from an empty `/app` (each run is limited to $3 and 50 minutes):
    ```bash
    cd tasks/slack-clone-course/student-files
    ./run_student_openai.sh 3
    ```
    Results go to `tasks/slack-clone-course/jobs/<date>__<time>/`. The tools' logs are in `agent/`:
    `section_driver.jsonl`, `conform.jsonl`, `ratchet.jsonl` and `independent_reviewer.jsonl`.
  - Score a run with our merged suite (needs the task image, which the first agent run builds):
    ```bash
    cd tasks/slack-clone-course
    bash scoring/score_merged.sh "jobs/<run folder>/final_task__<id>/artifacts/app"
    ```
    It prints the score out of 345 and writes the failing checks to `scoring/results/`.
