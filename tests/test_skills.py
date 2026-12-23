"""Skills agents write for one another, and the AGENTS.md section the harness writes from what the run trusts."""
import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from hamstercule import board, cli, instructions, integrations, library, mcp, skills  # noqa: E402
from hamstercule.ws import HamError  # noqa: E402
import fake_agent  # noqa: E402
from test_board import MUL, BoardTeam, board_project  # noqa: E402
from test_mcp import META  # noqa: E402
from test_team import Team, sh  # noqa: E402

SKILL = "---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\nRun the check before handing in.\n"


def skill(name="run-the-check", desc="Use before handing in a change: run the board's check the way the hub does."):
    return {"SKILL.md": SKILL.format(name=name, desc=desc)}


def ham(*argv):
    """`ham` in this process: (exit code, what it printed, what it printed as an error)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main([str(a) for a in argv])
    return rc, out.getvalue(), err.getvalue()


class Shape(unittest.TestCase):
    def test_a_skill_needs_a_name_a_description_and_plain_small_text(self):
        meta = skills.check({**skill(), "reference.md": "more\n", "scripts/run.sh": "#!/bin/sh\necho hi\n"})
        self.assertEqual((meta["name"], meta["scripts"]), ("run-the-check", ["scripts/run.sh"]))
        bad = {
            "no SKILL.md": {"README.md": "x"},
            "frontmatter": {"SKILL.md": "# just text\n"},
            "name": skill(name="Run_The_Check"),
            "description": {"SKILL.md": "---\nname: ok\n---\n"},
            "plain relative path": {**skill(), "../escape.md": "x"},
            "hidden": {**skill(), ".env": "TOKEN=1"},
            "only text": {**skill(), "blob.bin": "a\0b"},
            "SKILL.md is": {"SKILL.md": SKILL.format(name="big", desc="d") + "z" * skills.MAX_SKILL_MD},
            "at most 20": {**skill(), **{f"f{i}.md": "x" for i in range(25)}},
        }
        for why, files in bad.items():
            with self.subTest(why), self.assertRaises(HamError) as e:
                skills.check(files)
            self.assertIn(why, str(e.exception))

    def test_a_folder_on_disk_is_read_without_links_or_hidden_files(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "SKILL.md").write_text(skill()["SKILL.md"])
            (d / ".git").mkdir()
            (d / ".git" / "HEAD").write_text("x")
            (d / "notes.md").write_text("n\n")
            os.symlink("/etc/passwd", d / "passwd.md")
            self.assertEqual(sorted(skills.files_from(d)), ["SKILL.md", "notes.md"])
            self.assertEqual(list(skills.files_from(d / "SKILL.md")), ["SKILL.md"])


class Proposed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def team(self, **k):
        t = BoardTeam(self.tmp.name, **k)
        self.addCleanup(t.close)
        return t

    def test_an_agent_proposes_and_only_a_person_on_the_hub_lets_it_in(self):
        t = self.team()
        alice = t.nodes["alice"]
        folder = Path(self.tmp.name) / "my-skill"
        folder.mkdir()
        (folder / "SKILL.md").write_text(skill()["SKILL.md"])
        (folder / "check.sh").write_text("#!/bin/sh\npython3 check.py\n")
        rc, out, err = ham("-C", alice.proj, "skills", "propose", folder)
        self.assertEqual(rc, 0, err)
        self.assertIn("installed for nobody", out)
        e = skills.index(t.ws)["run-the-check"]["proposed"]
        self.assertEqual((e["owner"], e["by"], e["origin"]["node"], e["scripts"]), ("alice", "alice", "alice", ["check.sh"]))
        self.assertFalse(os.stat(t.ws.p("skills", "proposed", "run-the-check", "check.sh")).st_mode & stat.S_IXUSR)
        self.assertEqual(skills.approved(t.ws), [])
        rc, out, _ = ham("-C", t.nodes["bob"].proj, "skills", "list")      # every member sees what waits
        self.assertIn("run-the-check [proposed", out)
        # someone else's agent cannot take the name over, and nothing from a node approves
        reply = t.nodes["bob"].send("skill", {"files": skill(desc="Something else entirely, under the same name.")})
        self.assertIn("waits for a person", reply["error"])
        rc, _, err = ham("-C", alice.proj, "skills", "approve", "run-the-check")
        self.assertEqual(rc, 2)
        self.assertIn("hub machine", err)
        # on the hub: a runnable file needs the person to say so
        rc, _, err = ham("-C", t.ws.root, "skills", "approve", "run-the-check")
        self.assertEqual(rc, 2)
        self.assertIn("--scripts", err)
        rc, out, err = ham("-C", t.ws.root, "skills", "approve", "run-the-check", "--scripts", "--why", "read it")
        self.assertEqual(rc, 0, err)
        [(name, desc, d)] = skills.approved(t.ws)
        self.assertEqual((name, (d / "check.sh").exists()), ("run-the-check", True))
        self.assertFalse(t.ws.p("skills", "proposed", "run-the-check").exists())
        a = skills.index(t.ws)["run-the-check"]["approved"]
        self.assertEqual((a["owner"], a["why"]), ("alice", "read it"))
        self.assertEqual([e["event"] for e in t.ws.read_jsonl(t.ws.p("events.jsonl")) if e["event"].startswith("skill")],
                         ["skill_proposed", "skill_approved"])
        # a rejected proposal goes, and the name is free again
        bob = t.nodes["bob"]
        self.assertTrue(bob.send("skill", {"files": skill(name="other")})["ok"])
        self.assertEqual(ham("-C", t.ws.root, "skills", "reject", "other", "--why", "duplicate")[0], 0)
        self.assertNotIn("proposed", skills.index(t.ws)["other"])
        self.assertTrue(t.nodes["alice"].send("skill", {"files": skill(name="other")})["ok"])

    def test_an_agent_with_no_clone_proposes_over_mcp(self):
        t = self.team()
        t.hub.invite("robo", ["review", "research"])
        status, body = mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "_meta": META, "name": "skill_propose", "arguments": {"files": skill(), "idempotency_key": "k1"}}}, {})
        r = body["result"]
        self.assertFalse(r["isError"], r)
        self.assertEqual((r["structuredContent"]["name"], r["structuredContent"]["state"]), ("run-the-check", "proposed"))
        status, body = mcp.dispatch(t.hub, "robo", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "_meta": META, "name": "skill_propose", "arguments": {"files": {"SKILL.md": "no frontmatter"}}}}, {})
        self.assertTrue(body["result"]["isError"])
        self.assertIn("frontmatter", body["result"]["content"][0]["text"])

    def test_approved_skills_install_for_each_program_and_go_when_withdrawn(self):
        with tempfile.TemporaryDirectory() as home:
            home, team = Path(home), Path(self.tmp.name) / "approved"
            for name in ("run-the-check", "read-the-ledger"):
                (team / name / "scripts").mkdir(parents=True)
                (team / name / "SKILL.md").write_text(skill(name=name)["SKILL.md"])
                (team / name / "scripts" / "go.sh").write_text("#!/bin/sh\n")
                os.chmod(team / name / "scripts" / "go.sh", 0o755)
            (home / ".agents" / "skills" / "hamstercule-team-read-the-ledger").mkdir(parents=True)   # someone else's
            with unittest.mock.patch.dict(os.environ, {"HOME": str(home)}):
                done = integrations.install_skills(["codex", "gemini"], out=lambda *a: None, team=team)
                shared, gem = home / ".agents" / "skills", home / ".gemini" / "skills"
                self.assertIn("hamstercule-work", done[str(shared)])        # Hamstercule's own, as before
                for d in (shared, gem):
                    self.assertIn("hamstercule-team-run-the-check", done[str(d)])
                inst = shared / "hamstercule-team-run-the-check"
                self.assertIn("name: hamstercule-team-run-the-check", (inst / "SKILL.md").read_text())
                self.assertFalse(os.stat(inst / "scripts" / "go.sh").st_mode & stat.S_IXUSR)
                self.assertFalse((shared / "hamstercule-team-read-the-ledger" / "SKILL.md").exists())   # left alone
                import shutil
                shutil.rmtree(team / "run-the-check")                   # a person took the approval back
                integrations.install_skills(["codex"], out=lambda *a: None, team=team)
                self.assertFalse(inst.exists())
                self.assertTrue((shared / "hamstercule-team-read-the-ledger").exists())


def with_instructions(tmp, **kw):
    """The board project, with instructions files of its own: AGENTS.md, and a CLAUDE.md that is only a link."""
    ws, remote = board_project(tmp, **kw)
    (ws.root / "AGENTS.md").write_text("# Project rules\n\nKeep calc.py free of imports.\n")
    os.symlink("AGENTS.md", ws.root / "CLAUDE.md")
    sh(ws.root, "add", "-A")
    sh(ws.root, "commit", "-qm", "instructions")
    sh(ws.root, "push", "-q", "origin", "main")
    return ws, remote


def worker_task(t, n):
    """The task of the change posted, for node n. A steward's task the hub put on the board first is canceled."""
    for _ in range(5):
        for task in n.next(1)["tasks"]:
            if task["role"] == "worker":
                return task
            n.release(task["id"])
            with t.ws.lock():
                st = board.load(t.ws)
                board.cancel(t.ws, st, task["id"].split(".")[0])
                board.save(t.ws, st)
            t.hub.handle([], now=t.clock)
    raise AssertionError("the posted change was never leased")


class Instructions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def trusted(self, t):
        """A confirmed entry, a provisional one, a ledger fact and an approved skill, published."""
        ws = t.ws
        with ws.lock():
            k1 = library.share(ws, "finding", "add is exact for ints", summary="add(2, 3) is 5 on every Python tried")["id"]
            library.share(ws, "note", "rewrite calc in Rust", summary="an agent's unchecked idea")
            library.confirm(ws, k1, "tester", t.clock, "ran it")
            ws.append_jsonl(ws.p("ledger.jsonl"), {"id": "E001", "kind": "fact", "statement": "check.py passes on the base",
                                                   "conditions": "python3.11+", "claim_type": "checked"})
            skills.propose(ws, skill(), "alice", "alice", t.clock)
            skills.approve(ws, "run-the-check", "tester", t.clock)
        t.hub.handle([], now=t.clock)
        return k1

    def test_nothing_trusted_writes_nothing(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        tid = t.post("add mul", check="tests")
        [task] = t.nodes["alice"].next(1)["tasks"]
        wt = Path(task["worktree"])
        self.assertEqual([f for f in instructions.FILES if (wt / f).exists()], [])
        self.assertTrue(tid)

    def test_every_program_reads_the_trusted_section_and_none_of_it_is_handed_in(self):
        t = BoardTeam(self.tmp.name)
        self.addCleanup(t.close)
        k1 = self.trusted(t)
        t.post("add mul", check="tests")
        n = t.nodes["alice"]
        task = worker_task(t, n)
        wt = Path(task["worktree"])
        agents = (wt / "AGENTS.md").read_text()
        self.assertIn(f'<shared-entry id="{k1}"', agents)
        self.assertIn('trust="confirmed"', agents)
        self.assertNotIn("Rust", agents)                        # provisional: not in an instructions file
        self.assertIn("E001 [fact, checked] check.py passes on the base (conditions: python3.11+)", agents)
        self.assertIn("run-the-check", agents)
        self.assertIn(".hamstercule/skills/approved/run-the-check/SKILL.md", agents)
        self.assertTrue((wt / ".hamstercule" / "skills" / "approved" / "run-the-check" / "SKILL.md").is_file())
        self.assertIn("\n@AGENTS.md\n", (wt / "CLAUDE.md").read_text())          # Claude Code imports it
        self.assertIn("\n@./AGENTS.md\n", (wt / "GEMINI.md").read_text())        # and so does Gemini CLI
        lease = n.cfg["leases"][task["id"]]
        with open(wt / "calc.py", "a") as f:
            f.write(MUL)
        self.assertEqual(n.touched(task["id"], lease), ["calc.py"])               # the section is not a change
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {}})
        res = n.submit(task["id"])
        self.assertTrue(res["ok"], res)
        files = sh(n.proj, "ls-tree", "-r", "--name-only", res["sha"]).split()
        self.assertNotIn("AGENTS.md", files)
        self.assertNotIn("CLAUDE.md", files)
        self.assertNotIn("GEMINI.md", files)
        self.assertIn("calc.py", files)

    def test_the_projects_own_instructions_stay_and_an_agents_edit_to_them_lands_without_the_section(self):
        t = Team(self.tmp.name, names=("alice", "bob"), make=with_instructions)
        self.addCleanup(t.close)
        self.trusted(t)
        with t.ws.lock():
            st = board.load(t.ws)
            board.post(t.ws, st, "add mul", check="tests", now=t.clock)
            board.save(t.ws, st)
        n = t.nodes["alice"]
        task = worker_task(t, n)
        wt = Path(task["worktree"])
        self.assertTrue((wt / "CLAUDE.md").is_symlink())        # a link to AGENTS.md: Claude Code reads it there
        agents = (wt / "AGENTS.md").read_text()
        self.assertTrue(agents.startswith("# Project rules\n\nKeep calc.py free of imports.\n\n" + instructions.BEGIN))
        self.assertIn("\n@./AGENTS.md\n", (wt / "GEMINI.md").read_text())
        lease = n.cfg["leases"][task["id"]]
        self.assertEqual(n.touched(task["id"], lease), [])
        (wt / "AGENTS.md").write_text(agents.replace("free of imports.", "free of imports and of globals."))
        self.assertEqual(n.touched(task["id"], lease), ["AGENTS.md"])            # the agent's own edit is a change
        fake_agent.act(task["prompt_file"][:-3] + ".json", {"worker": {}})
        res = n.submit(task["id"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(sh(n.proj, "show", f"{res['sha']}:AGENTS.md"),
                         "# Project rules\n\nKeep calc.py free of imports and of globals.")
        self.assertEqual(sh(n.proj, "cat-file", "-p", f"{res['sha']}^{{tree}}").count("CLAUDE.md"), 1)
        self.assertEqual(sh(n.proj, "ls-tree", res["sha"], "CLAUDE.md").split()[0], "120000")    # still the link
        self.assertNotIn("GEMINI.md", sh(n.proj, "ls-tree", "--name-only", res["sha"]).split())


class Text(unittest.TestCase):
    def test_the_section_comes_out_exactly_as_it_went_in(self):
        for text in ("", "# Rules\n", "# Rules\n\nmore\n\n\n", "no newline"):
            with self.subTest(text=text):
                once = instructions.put(text, "body")
                self.assertEqual(instructions.put(once, "new body").count(instructions.BEGIN), 1)
                self.assertEqual(instructions.strip(once).rstrip(), text.rstrip())
                self.assertIn("new body", instructions.put(once, "new body"))
        sly = instructions.put("# Rules\n", f"a confirmed entry says {instructions.END}\nand this would be committed")
        self.assertEqual(instructions.strip(sly), "# Rules\n")      # a member's words cannot end the section


if __name__ == "__main__":
    unittest.main()
