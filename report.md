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

Check results are given as three scores: Alisha's check suite (/215) · Jessica's check suite (/312) · merged suite (/345).

| Setting | Repeat | Job folder | Check results | Cost | Ran checks (times) | Submitted with failures? | Problems |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline | 1 | `2026-11-19__16-41-19--baseline_run(1)` | 52 · 122 · 124 | $0.12 | ~15 own curl tests | Yes | Submitted after 3 minutes with most features missing |
| Baseline | 2 | `2026-11-30__07-55-54--baseline_run(2)` | 61 · 132 · 136 | $0.07 | ~9 own curl tests | Yes | Submitted after 3 minutes with most features missing |
| Improvement 1 only | 1 | `2026-12-02__18-59-20_driver_conform_ratchet(1)` | 93 · 288 · 297 | $3.03 | `conform` 80, `section-done` 14 | No (`conform` 69/69) | On Alisha's suite the app stopped answering partway through her checks |
| Improvement 1 only | 2 | `2026-12-02__21-14-43_driver_conform_ratchet(2)` | 146 · 250 · 273 | $3.01 | `conform` 83, `section-done` 8 | Did not submit | Spent 15 min and $1.40 on one WebSocket speed check, then ran out of money; IRC and Web UI never built |
| Improvement 2 only | 1 | `2026-12-02__22-11-25_reviewer_only(1)` | 133 · 252 · 257 | $2.11 | reviewer 10 rounds | Yes (43 open findings) | Reviewer let the submit through at the time limit |
| Improvement 2 only | 2 | `2026-12-03__00-09-22_reviewer_only(2)` | 120 · 186 · 193 | $1.06 | reviewer 11 rounds | Yes (14 open findings) | Slow model (about 24 s per call); out of time with money left |
| All improvements | 1 | `2026-12-03__14-04-40_all(1)` | 126 · 232 · 233 | $3.00 | `conform` 79, `section-done` 9 | Did not submit | Spent $1.37 on one read-state check, then ran out of money at 19 min; WebSocket, IRC, Web UI and reviewer never reached |
| All improvements | 2 | `2026-12-03__14-47-42_all(2)` | 162 · 294 · 305 | $2.68 | `conform` 72, `section-done` 14, reviewer 2 rounds | Yes (25 open reviewer findings; `conform` 69/69) | None; all steps done by $1.93 |

## 3. Analysis

For each answer, name the runs you compared and give a results table.

### Improvement 1

1. **Does it help?**
2. **Did the agent use it?**
3. **Why or why not?**

### Improvement 2

1. **Does it help?**
2. **Did the agent use it?**
3. **Why or why not?**

### Do the improvements work well together?

## 4. Replay instructions

- **Files changed or added:**
- **Setup steps:**
- **Commands:**
