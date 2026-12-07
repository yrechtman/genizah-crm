"""Detached deep-work runner: the bot's escalation tier.

A chat turn is meant to take seconds, so a job that takes forty tool calls would
hold up its conversation (and, on Telegram's single poller, everyone's) for its
whole duration. `deep_work` (crm_tools) therefore writes a spec file and spawns
this script detached; the chat turn returns immediately and the worker reports
back over the same channel when done.

Deliberately NOT a bigger agent: it runs the same `agent.respond` loop with the
same tools and the same write fences — create/update/merge only, no mail to a
thread (email_ctx stays None, so reply_all has nobody to write to), no nested
deep_work. What it adds is solitude and time: it works a self-contained brief to
completion without asking questions, then delivers one report. A job that feels
recurring ends with a "PLAYBOOK:" line — the seed of a future writing guide
(bot/skills/) or tool — kept in proposals.jsonl beside the job specs.

Run: deep_worker.py <spec.json>   (spawned by crm_tools.deep_work, never by hand)
"""

import json
import os
import sys
import time
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import config  # noqa: F401 — puts the repo root + scripts/ on sys.path, loads .env
import agent
import crm_tools
import deliver
import busy
import error_queue

BRIEF = """[Detached deep-work job, dispatched from your conversation with {first}.
Nobody reads anything until you finish: work the task to completion without asking
questions — where something is ambiguous, make the sensible call and say so in the
report. You cannot send email from here, and there is no further
deep_work to hand off to: this IS the deep work. Aim to finish within ~40 tool
calls; if the job is genuinely bigger, stop there and report what's done and what
remains. When done, reply with the report itself — chat-friendly plain text for
{first}: lead with the outcome, list what you changed, flag every judgment call.
If this felt like a job that will recur, end with ONE line starting "PLAYBOOK:"
naming the guide or tool that would make it one step next time.]

Task from {first}: {task}

Context handed along by the dispatching conversation: {context}"""


def _log_playbook(spec, report):
    marker = "PLAYBOOK:"
    if marker not in report:
        return
    line = report[report.rindex(marker) + len(marker):].strip().split("\n")[0].strip()
    if not line:
        return
    path = os.path.join(os.path.dirname(spec["_path"]), "proposals.jsonl")
    with open(path, "a") as f:
        f.write(json.dumps({"when": time.strftime("%Y-%m-%d %H:%M"), "task": spec["task"][:300],
                            "owner": spec["owner_email"], "playbook": line[:500]}) + "\n")


def main(spec_path):
    with open(spec_path) as f:
        spec = json.load(f)
    spec["_path"] = spec_path
    me = agent.person(spec["owner_email"])
    crm_tools.CONTEXT["in_deep_worker"] = True  # fence: no nested dispatch
    brief = BRIEF.format(first=me["first"], task=spec["task"],
                         context=spec.get("context") or "(none)")
    t0 = time.time()
    print(f"deep work start: {spec['task'][:120]!r} for {spec['owner_email']}")
    try:
        # a deploy's restart would take this job with it (same cgroup as the bot that
        # spawned it), so it holds a marker like any turn
        with busy.busy("deep"):
            report = agent.respond([], brief, owner_email=spec["owner_email"],
                                   source=spec["source"])
    except Exception:
        url = error_queue.file_error("deep-work", traceback.format_exc(),
                                     context=f"{spec['owner_email']}, task: {spec['task'][:80]}")
        report = "The deep-work job hit an error and stopped before finishing."
        if url:
            report += f"\nFiled to the error queue: {url}"
        deliver.deliver(spec.get("reply_to"), report)
        raise
    print(f"deep work done in {int(time.time() - t0)}s, report {len(report)} chars")
    deliver.deliver(spec.get("reply_to"), report)
    deliver.remember(spec.get("reply_to"), spec["source"],
                     f"[deep-work report]\n{report}", label="deep work")
    _log_playbook(spec, report)


if __name__ == "__main__":
    pidfile = os.path.join(os.path.dirname(os.path.abspath(sys.argv[1])), "running.pid")
    try:
        main(sys.argv[1])
    finally:
        try:
            os.remove(pidfile)
        except OSError:
            pass
