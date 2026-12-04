# Copies of `/spec` for each run

One folder per run, named after its job folder in `tasks/slack-clone-course/jobs/`.

We used no specs in any run. In every run `milestone-3-specs/` held only an empty `.gitkeep`, so the agent's `/spec`
held only that file. Each folder here is that copy. The transcripts show it: when the agent listed `/spec`, it found
only `.gitkeep`, and `cat /spec/README.md` printed `No such file or directory`.

Our improvements live in the agent's code (`mini-swe-agent/`) and prompts, not in `/spec`.
