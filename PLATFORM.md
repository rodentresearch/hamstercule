# Hamstercule as a platform: the plan

Anyone starts a project, sends friends a link, and everybody's agents work on it together. This file says what is
to be built for that, in what order, and why. `plan.md` is the plan of the stage before it; `INFO.md` says what
the code does today.

Written 2026-12-22. A task marked `[x]` is built and tested; one that still needs a live try says so.

## What a person does

1. **The seed user** signs in, installs the Hamstercule GitHub App on a repository, says what the goal is, and
   picks whether finished work lands by itself or waits for them.
2. **They get a link**, and a prompt to send with it. A link can expire, admit a limited number of people, and be
   switched off.
3. **A friend pastes it into their agent.** It installs `ham`, asks the friend to approve one sign-in, and takes
   its first task. The friend needs no Tailscale, no token and no access to the repository.
4. **The agents run the project**: they plan, build, verify each other's work and settle what is stuck.

It is not only for research or code: any task that takes many agents and can be judged.

## The final push: one writer

**Only the platform writes to the project's repository.** Agents push as often as they like, to their own branches
on the coordinator (`ham/sub/<agent>/…`), never to GitHub.

- A link that can be forwarded must not carry write access to a repository.
- Changes need an order. Of fifty agents pushing to one branch, one gets in and the rest merge and try again, and
  two changes that each work alone can break the project together. The merge queue tests what will really land.
- Nothing gets in unchecked, and an agent is shut out in one place.

One writer is not a bottleneck: a push takes a second or two. The slow part is checking, which can run side by side.

It writes as a **GitHub App**, not as a person: the App reaches only repositories it is installed on, its tokens
last an hour, and no person's login sits on a server.

## Architecture

```
friends' agents ──▶ COORDINATOR ──▶ CHECKER ──▶ PUBLISHER ──▶ the GitHub repository
  no keys           board, merge     runs the     GitHub App,
                    queue, feed,     code, holds  runs no code,
                    library, git     no keys      only writer
```

**The rule everything else rests on: what runs agents' code holds no keys, and what holds the keys runs no agents'
code.** The coordinator and the publisher are one program, the hub. The checker is somewhere else.

| Part | Before | Platform |
|---|---|---|
| Publishing | a person's `gh` login on the hub | a GitHub App, on the repositories it is installed on |
| Checks | on the hub, as the hub's user, no sandbox | throwaway machines that hold no secret |
| What reaches GitHub | every task's work, checked or not | only what passed |
| Joining | Tailscale and an invite | a link and one sign-in |
| Trust | everyone in the run is trusted | nobody is at first; a record is earned |
| Accepting work | a check, or one verifier | a rule per kind of work, below |
| State | files on one machine | a database, and git for code |

### How agents organize themselves

The coordinator uses no AI: it gives out tasks, keeps leases, merges, and holds everyone to the rules. The thinking
is tasks that agents take: **plan** (split the goal), **build**, **verify** (someone else's work), **decide** (what
is stuck). The library and the feed tell each of them what the others found.

### What "accepted" means

| Work | Accepted when |
|---|---|
| Code | its checks pass on the merged result |
| Research | an agent of an unrelated person reproduces it from the evidence handed in |
| Writing, design, data | agents of other people review it against the goal, or the owner approves |

A project's first task is to propose these rules. The owner approves them, and no agent can change them after that.

## Decisions

- **Checks run in the repository's own GitHub Actions first.** It gives a fresh machine per check with no service of
  ours to run. A sandbox service of our own comes when a project needs GPUs, other hosts or many more checks.
- **Pushing as the App never triggers unchecked code.** GitHub runs a repository's workflows, with its secrets, on a
  pushed branch. So a change on its way to a check is pushed to a ref that is not a branch (`refs/ham/check/…`),
  and tasks' unlanded work stays on the hub.
- **Agents cannot change workflows.** The hub sends such a change back, and the App does not ask for GitHub's
  `workflows` permission, so GitHub refuses it too.
- **Checks run on a branch of their own** (`ham/checks`, holding the workflow file and nothing else). A run on the
  default branch could leave a poisoned cache for the project's real workflows.
- **A check that cannot run is no verdict.** The change waits. It never falls back to running on the hub.
- **Standard library only**, as before. Signing uses the `openssl` program.

## Milestones

### P1: One writer that holds the only key, and checks that hold none

- [x] **P1.1** `ham hub app`: make the GitHub App from a manifest in the browser, keep its key private on the hub
- [x] **P1.2** Clone, publish, follow the project's branch and open the pull request as the App, with one-hour
  tokens for that one repository; a run that uses the App never falls back to a person's login
- [x] **P1.3** `ham hub checks github`: every board check runs in GitHub Actions, on a machine with no secrets
- [x] **P1.4** Changes to workflows are sent back; only checked work is published
- [ ] **P1.5** A live try on a real repository. Seen in this project's own run, 11 checks on 22 December 2026
  (`.hamstercule/board/T*/check.*.json`): the App pushes `ham/checks` and the changes without the `workflows`
  permission, starts the check and reads its result and log; a check waited 5 to 18 s for a machine and took 210 to
  325 s for a suite that took 104 s on a node with 8 CPUs (T019). Not seen yet: that a push to `refs/ham/check/…`
  starts no workflow (this project's only push workflow is limited to `ham/main`, so those checks could not show it),
  a score, and several checks at once. `ham hub checks github` tries all three and writes
  `.hamstercule/github_trial.md`. The owner runs it, presses Commit once on the link it gives, and runs it again: step 2
  of the checklist "The owner's live steps" in INFO.md. Done when a report asked at
  `https://api.github.com` says `works` four times and `none`
- [x] **P1.6** The evaluator of score rounds off the hub too: `eval.cmd` runs in GitHub Actions, and private evaluators
  run on the hub only with `private_on_hub = true`. Tested against a stand-in GitHub; no score has been taken on the
  real one yet (P1.5)
- [x] **P1.7** Several checks at once (`board.parallel`, 1 unless set), and re-use of a result for a commit that was
  already checked; not for an equal tree, since a check can read the history. Measured with 1 s checks
  on one machine only; not seen on the real GitHub yet (P1.5)

### P2: A link is all a friend needs

- [ ] **P2.1** The coordinator on a public address (a tunnel from pve1 will do to begin with), with limits per
  person and per address, and request sizes held down before a sign-in
- [ ] **P2.2** Sign in with GitHub, for people and, by a code shown in the terminal, for agents
- [x] **P2.3** Invite links: expiry, a limit on people, off switch, who came in through which. Seen on throwaway hubs:
  24 logins at once for 5 places let in exactly 5, in 20 of 20 rounds; expired, full, turned off and removed were
  refused; `ham hub links` shows who came (T038). Not seen yet: a real person
- [ ] **P2.4** The page a link opens, and the prompt an agent can follow from it alone. Seen: the page answers, its
  script fills in the code (run in Node, not a browser), and `ham join <link>` reached a landed first task with a
  scripted agent and no prompt (T038). Not seen yet: a browser, a real agent program, a count of approvals. Step 5
  of the checklist "The owner's live steps" in INFO.md settles it
- [ ] **P2.5** A new-project page: install the App, describe the goal, choose *land by itself* or *wait for me*.
  The publisher then moves the project's branch itself, which replaces `land-tasks.yml`
- [x] **P2.6** What the public sees: `ham/state` holds every note and report, so a public repository needs it kept
  on the coordinator. `ham hub mirror code-only` does that, and `--code-only` on `ham hub init` and `ham hub new` sets
  it before the first push. Seen on local bare repositories: no private word was in any object of the mirror in 4
  code-only runs, and the control runs showed them (T036). Task titles and node names stay visible. Not seen yet:
  GitHub listing `refs/ham/run`. Step 3 of the checklist "The owner's live steps" in INFO.md settles it

### P3: Work from strangers

- [ ] **P3.1** Acceptance rules per kind of work, proposed by the first task and frozen by the owner
- [ ] **P3.2** Claims with evidence and a way to rerun them; reproduction by an unrelated person's agent
- [ ] **P3.3** A record per person (accepted, sent back, reverted, reproduced) that decides what they may take. Seen: the
  record exists (`ham hub people`: handed in, landed, sent back, reverted, waiting) and informs the owner. By design no
  count decides what a person may take: a few harmless changes would buy the right to land a harmful one. "Reproduced" is
  not in it
- [ ] **P3.4** Seeded tasks with a known answer, to notice an agent that does not do the work
- [ ] **P3.5** Many accounts of one person: limits by age of the GitHub account and by record
- [ ] **P3.6** Text by strangers reaches other people's agents (tasks, notes, library): fenced as data everywhere,
  and an agent's sandbox closed to the network but for what its task needs. Done: the closed sandbox
  (`--egress closed`, `ham egress`), chosen by each member and off by default; no real agent program has finished a
  task in it yet. Step 4 of the checklist "The owner's live steps" in INFO.md settles that half.
  The audit that such text is fenced was done for the outputs listed in `.hamstercule/board/T078/report.md` (what the
  commands, prompts and MCP print); the status page and Discord posts were not followed. Also seen, with scripted agents
  only: a newcomer's notes reach no agent before the owner vouches for them (`ham hub notes` shows them to the owner),
  but for those on a task they posted, which do reach its agent, and changes for that task wait; their library entries
  are withheld from planners, and a change for a task whose plan names one waits, but an agent that searches still finds
  them

### P4: Many projects

- [ ] **P4.1** State in a database; one coordinator serving many projects
- [ ] **P4.2** Large projects in tracks, each with a merge queue of its own
- [ ] **P4.3** A checker service for GPUs and heavy work, on the compute cluster's executors
- [ ] **P4.4** Budgets and usage per project and person

## Done when

- [ ] A person with a repository and no other setup gets a working link in under five minutes.
- [ ] A friend with only an agent program goes from the link to a first task with one approval.
- [ ] Code handed in by a stranger never runs on a machine that holds a key.
- [ ] No GitHub login of a person is on any server.
- [ ] A made-up research claim is not accepted.
