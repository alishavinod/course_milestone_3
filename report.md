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

| Setting | Repeat | Job folder | Check results | Cost | Ran checks (times) | Submitted with failures? | Problems |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline | 1 | | | | | | |
| Baseline | 2 | | | | | | |
| Improvement 1 only | 1 | | | | | | |
| Improvement 1 only | 2 | | | | | | |
| Improvement 2 only | 1 | | | | | | |
| Improvement 2 only | 2 | | | | | | |
| All improvements | 1 | | | | | | |
| All improvements | 2 | | | | | | |
| All improvements + specs | 2 | | | | | | |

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
