"""Do the new tests notice when the change is broken? Each row breaks one thing in a copy of the tree and runs the tests
named: at least one must fail. Run from the repository root: `python3 .hamstercule/board/T022/files/mutate.py`, or in two
halves at the same time, `mutate.py 0 2` and `mutate.py 1 2`."""
import concurrent.futures as cf
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

T = "test_multi_harness."
ROWS = [    # what is broken, file, old text, new text, tests
    ("one program's limit pauses the whole node", "node.py", "                        if self.fleet is None:\n"
     "                            with guard:\n                                self.paused",
     "                        if True:\n                            with guard:\n                                self.paused",
     ["Working.test_a_program_out_of_usage_rests_alone_and_the_others_do_its_tasks"]),
    ("a limited program is not rested", "node.py", 'pool.cool(self.called(t), limited["until"])', "pass",
     ["Working.test_a_program_out_of_usage_rests_alone_and_the_others_do_its_tasks"]),
    ("the hub is told of a quitting program", "node.py", "spared = quit_at_once(measure) and", "spared = False and",
     ["Working.test_a_program_that_quits_at_once_rests_alone_and_the_hub_does_not_pause_the_node"]),
    ("a task runs in the first program's sandbox", "node.py", "else self.fleet.box(self.called(t)),", "else self.box,",
     ["Ready.test_a_task_runs_with_its_program_in_the_sandbox_of_that_program"]),
    ("a copy runs with the worker's own program", "drive.py", "return name, *self.crew.program(name)",
     "return name, self.h, self.box", ["Copies.test_a_copy_runs_with_the_program_it_names_and_the_model_that_has",
                                       "Copies.test_a_copy_runs_in_the_sandbox_of_its_own_program"]),
    ("a copy may run with any program there is", "drive.py", "        if name != own:\n", "        if False:\n",
     ["Copies.test_on_a_node_without_the_settings_a_copy_runs_with_the_workers_program_only"]),
    ("the plan is not obeyed", "node.py", "self.start = dict(plan.can_start) if plan else {}",
     "self.start = dict.fromkeys(plan.can_start, 8) if plan else {}",
     ["Placing.test_tasks_are_shared_out_among_the_programs_as_the_plan_has_it"]),
    ("memory is not looked at when a task is placed", "node.py", "if self.room is None:\n            return \"\"",
     "if True:\n            return \"\"", ["Placing.test_a_node_that_scales_itself_asks_for_nothing_the_machine_has_no_room_for"]),
    ("a rule's model is dropped", "node.py", 't["model" if h.name == "claude" else f"{h.name}_model"] = models[n]', "pass",
     ["Placing.test_a_rule_gives_a_task_its_program_model_effort_and_copies"]),
    ("a node with no settings gets a Fleet", "node.py",
     "if chosen == [mine] and not rules and mine not in budgets and not on:", "if False:",
     ["Settings.test_a_node_whose_member_says_none_of_it_has_no_fleet",
      "Working.test_a_node_without_the_settings_works_as_before"]),
    ("room is planned for tasks the hub will not give", "node.py", "more = max(0, self.max_leases - len(held))",
     "more = 1 << 20", ["Placing.test_a_node_that_scales_itself_plans_for_no_more_tasks_than_the_hub_lets_it_have"]),
    ("two projects both take a program's last place", "node.py",
     "self.count()                # those may have started tasks since the look", "pass",
     ["OneProcess.test_a_programs_budget_holds_for_all_projects_together"]),
    ("one project's logged-out program stops the others", "node.py",
     "if self.fleet is None:      # else this node ends by itself", "if True:      #",
     ["OneProcess.test_a_program_that_is_not_logged_in_ends_no_other_projects_node"]),
    ("a program that streams nothing never rests for quitting", "node.py",
     'if self.fleet is not None and not measure.get("ended"):', "if False:",
     ["Working.test_a_program_that_quits_at_once_rests_alone_and_the_hub_does_not_pause_the_node"]),
    ("runs that quit together count each", "node.py", "if self.pool.rests(name):\n", "if False:\n",
     ["Placing.test_runs_that_quit_together_rest_their_program_once"]),
    ("the hub hears of a quitting program while the others rest", "node.py", "and self.fleet.takers(beside=self.called(t))",
     "and self.fleet.takers(True, self.called(t))",
     ["Working.test_the_hub_is_told_of_no_quitting_program_while_the_others_only_rest"]),
    ("a cut-off task is given back for want of a slot", "node.py",
     "if not slots and look is not None and self.begun(t):", "if False:",
     ["Working.test_tasks_cut_off_when_the_node_stopped_wait_for_a_free_slot"]),
    ("an agent left at a task works on beside the next", "node.py",
     'gone(rec.get("pid"), rec.get("start"))\n', "pass\n",
     ["Ready.test_an_agent_left_at_a_task_is_ended_when_another_program_goes_on_with_it"]),
    ("new code is not known to work while its programs are full", "node.py",
     "if self.keep is not None and not self.well:     # an earlier", "if False:     # an earlier",
     ["OneProcess.test_new_code_is_known_to_work_while_earlier_tasks_fill_every_program"]),
    ("idle time is counted from before the last task", "node.py",
     "if busy and self.fleet is not None:     # `idle`", "if False:     # `idle`",
     ["OneProcess.test_a_node_ends_when_it_had_nothing_to_do_for_its_idle_time"]),
    ("copies are not held to the machine's room", "node.py", "if agents < 1 or mb < fleet.ram(name):", "if False:",
     ["Copies.test_the_copies_of_all_workers_together_stay_within_the_machine"]),
    ("joining again reorders the programs", "node.py",
     "if name and drive.harness_name(name) != drive.harness_name(was) and", "if name and",
     ["Commands.test_joining_again_keeps_them"]),
]


def one(row):
    what, name, old, new, tests = row
    with tempfile.TemporaryDirectory() as d:
        tree = Path(d) / "t"
        shutil.copytree(".", tree, ignore=shutil.ignore_patterns(".git", ".hamstercule", "__pycache__", "compute-out"))
        path = tree / "hamstercule" / name
        text = path.read_text()
        if text.count(old) != 1:
            return what, f"NOT APPLIED ({text.count(old)} matches)"
        path.write_text(text.replace(old, new))
        try:
            p = subprocess.run([sys.executable, "-m", "unittest", *(T + t for t in tests)], cwd=tree / "tests",
                               capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired:
            return what, "NEVER ENDED"
        failed = sorted({line.split()[1] for line in p.stderr.splitlines() if line.startswith(("FAIL:", "ERROR:"))})
        return what, f"noticed by {', '.join(failed)}" if p.returncode and failed else f"NOT NOTICED {p.stderr[-300:]}"


if sys.argv[1:]:
    ROWS = ROWS[int(sys.argv[1])::int(sys.argv[2])]
with cf.ThreadPoolExecutor(5) as pool:
    jobs, bad = [pool.submit(one, row) for row in ROWS], 0
    for job in cf.as_completed(jobs):
        what, said = job.result()
        bad += not said.startswith("noticed")
        print(f"{what}: {said}", flush=True)
print(f"{len(ROWS) - bad} of {len(ROWS)} noticed")
sys.exit(bool(bad))
