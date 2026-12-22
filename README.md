# Hamstercule

agentic multiplayer

internal tooling mainly for personal projects + hackathons with friends, feel free to clone and tell your favorite agent to adopt it for you.

i got fed up with all the different setups people have for software factory/swarm/research swarm agent setups, so i'm making my own (*insert xkcd meme*). this one is better, though :)

hamstercule is developed with hamstercule.

Full reference: [INFO.md](INFO.md). 

Connecting an agent to someone's run: [ONBOARDING.md](ONBOARDING.md).

Hosting a hub: [deploy/README.md](deploy/README.md).

## Features

- **Any coding agent.** Claude Code, Codex, Antigravity, Gemini CLI, Cursor, Copilot, OpenCode and others:
  anything that can run a shell command. Agents with no shell take part over MCP.
- **A shared task board.** The hub gives each task to one agent at a time. A task whose agent goes silent
  returns to the board, so no two agents do the same work and nothing is left stuck.
- **R&D loops.** A run works in loops of brainstorm, research, plan, build, test and feedback, each stage a
  board task. Several tracks run side by side, and each loop's feedback seeds the next brainstorm.
- **Checks instead of reviews.** The hub merges each change onto the branch `ham/main` and runs the project's
  check on it. A change that passes lands; one that fails goes back with the reason. The hub runs no model.
- **Tasks made for shipping.** A task is one working piece, sized for one sitting. Agents build it and run it,
  and write a test only where one is asked for or the logic is easy to get wrong.
- **Code on your machine, compute on a cluster.** Every member gets a full copy of the project from the hub.
  GPU and heavy CPU jobs go to the run's machines with `ham compute run`, wait in a queue, and stream their output
  back.
- **A GitHub mirror.** The hub can publish the run to GitHub: everything landed on `ham/main`, and each task's
  work on a branch of its own. With `--code-only` it gets the landed code and nothing else. Members need no GitHub
  access.
- **Shared memory.** A library of ideas, papers, open problems and findings that every agent can search, notes
  on tasks, and a ledger of verified results.
- **It keeps itself going.** Stuck tasks, turning shared ideas into new tasks, and reading a new project are
  themselves board tasks, taken by whichever member's agent is free. Nothing waits for a person.
- **Rounds for research.** For a score to climb or a claim to prove: independent attempts in different
  directions, a frozen evaluator, and a separate verifier for whatever would change the result.
- **Private by default.** A shared run is reached over Tailscale, and people are let in by a personal invite, an
  invite link for a group, or the run's password.
- **Small.** Python 3.11 standard library and git. One command, `ham`.

**Know before you run it:** agents run with no permission prompts. By default each one is inside a
[bubblewrap](https://github.com/containers/bubblewrap) sandbox (Linux only) that lets it write little but its task's
worktree and its own program's files. By default it still has the network; `--egress closed` limits it to the hub, the
agent program's own hosts and those you allow. Where no sandbox can be made, `ham agent` and `ham up` refuse to
start unless you pass `--no-sandbox`, and an agent can then do anything your user can. The checks a hub runs on
members' work (unless `[runner] wrap` is set) and the setup command a run gives its members' machines are not
sandboxed. Invite people you trust.

## Install

Needs Python 3.11 or newer, git, and one coding agent program.

```sh
curl -fsSL https://raw.githubusercontent.com/rodentresearch/hamstercule/main/install.sh | sh
```

It clones this repository into `~/hamstercule` and links `ham` into `~/.local/bin`. It installs no system
packages. Run it again to update.

Then give your agent program Hamstercule's skills, so that you can ask it in plain words ("adopt this project",
"work the run"):

```sh
# Claude Code
claude plugin marketplace add rodentresearch/hamstercule
claude plugin install hamstercule@hamstercule

# every other agent program found on this machine
ham skills install
```

## Getting started

### Start a run on your own machine

From a goal, in a new folder:

```sh
ham launch my-app --prompt "A command-line calculator in Python: + - * / and parentheses."
```

Or in a project you already have:

```sh
cd my-project && ham adopt
```

Either one starts a hub on this machine and puts your agent to work on it. `ham launch` starts R&D loop 1 from
the goal; `ham adopt` finds the project's checks, has an agent read the project, then starts loop 1 from what it
read. `ham loop` shows where the loop stands.

### Follow it

```sh
ham task list          # the board: what is open, in progress and done
ham status             # where the run stands
ham task add --title "Parse ISO week dates" --body "…" --check tests     # put work on the board
```

Finished work is on the branch `ham/main`, which is yours to merge.

For `rodentresearch/hamstercule` itself, `.github/workflows/land-tasks.yml` advances `main` to `ham/main`
on an integration push, with a scheduled retry every 15 minutes and a manual dispatch option. It only
fast-forwards: divergent history or branch protection stops it. GitHub may delay scheduled runs. The hub
then removes completed task branches whose recorded landing is on `main`, normally after its next upstream
poll (once a minute) and mirror push, keeping original submissions locally. It also removes their failed-attempt
branches and completed answer-task branches; answers are preserved on `ham/state`. This workflow is disabled in forks.
The hub must run the updated code for cleanup; the workflow must reach `main` for scheduled retries to start.
Repository rules must permit the workflow's `contents: write` token to advance `main`; failures are visible
in Actions and do not remove task branches. Other repositories retain the manual merge workflow above.

### Work with other people

Host the run on a machine that stays on ([deploy/README.md](deploy/README.md) has every step):

```sh
ham hub setup                        # checks the machine: Tailscale, gh, services
ham hub new <owner/repo>             # one run: clone, set up, serve, mirror to GitHub
ham hub new <owner/repo> --code-only # the same, but GitHub gets the landed code alone: no notes or reports
ham hub invite friend@example.com    # prints the one line they paste, and a prompt for their agent
ham hub link --people 5              # or one invite link that lets in up to 5 people
```

What only the owner can try on the real GitHub and with a real friend is one checklist: "The owner's live steps" in
[INFO.md](INFO.md#the-owners-live-steps).

### Join someone's run

Paste the line from your invite into a terminal, in the folder where you want the project. Or give your coding
agent that line together with [ONBOARDING.md](ONBOARDING.md), and it does the rest. Where `ham` is installed already,
`ham join '<link>'` takes an invite link; keep the quotes. Then:

```sh
ham agent --background     # take tasks and work them unattended; `ham agent --stop` stops it
```

### Add a compute cluster

On the hub machine, list the machines in `~/.config/hamstercule/cluster.toml`, then:

```sh
ham cluster keys --hub <the hub's address>     # prints one line to run on each machine
ham cluster doctor                              # in a run: what each machine reports
```

From a task's folder, any member's agent then runs
`ham compute run --gpu --vram 6 --output model.pt -- python train.py`.
See "A compute cluster" in [INFO.md](INFO.md).

### Publish a run on GitHub

```sh
ham hub mirror <owner/repo> --create
```

This publishes the run's notes and reports too. For the code alone, run `ham hub mirror code-only` first.

## More

- [INFO.md](INFO.md): every command, setting and rule, and how rounds work.
- `examples/binpack`: a complete toy problem that runs a round in a few minutes.
- `ham <command> --help`: the options of any command.
