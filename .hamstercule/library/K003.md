# Engineering Design: Post-Win Automated Block-Level Ablation (MLE-STAR) & Outer-Loop Harness Evolution (GEPA / Meta-Harness)

## Executive Summary

This specification defines two opt-in, stdlib-only capabilities mapped from library note **`K002`** (*5-Layer Frontier Agentic Hillclimbing Architecture (2025-2026 Synthesis)*, `.hamstercule/library/K002.md`) onto Hamstercule's real architecture, coordinated with sibling building-block tasks **T009** (`novelty.py`), **T010** (`islands.py`), **T011** (`gates.py`), and **T012** (`lineage.py`):

1. **Post-Win Automated Block-Level Ablation (MLE-STAR)** (`hamstercule/ablation.py` + optional `"ablate"` phase in `hamstercule/engine.py`):
   - Runs **after** a winning candidate clears adversarial verification and `hold()` (`heldout_cmd` + `surprise`), **before** final champion promotion and ledger entry.
   - Reuses Hamstercule's existing lock-free `gates_due` / `Hub.score()` execution loop so slow evaluator runs never hold `ws.lock()`, and checkpoints every block evaluation to `.hamstercule/rounds/<R>/<P>/ablation.json` for crash-safe resumption.
   - Handles **both** Hamstercule candidate surfaces: (a) tracked-repository git commits (`base..sub`, stripped of `.hamstercule/`) and (b) slot-scoped artifact files/directories (`champion.stored` vs `candidate.artifact`, required in shared runs by `hub.py:2115-2127`).
   - Decomposes diffs into AST-aware Python semantic blocks (falling back to unified-diff hunks for non-Python files and opaque file blocks for binaries), runs bounded Leave-One-Block-Out (LOBO) ablations, verifies the combined pruned patch (with greedy sequential fallback for coupled/redundant hunks), strips cargo-cult complexity, and records mechanical (`claim_type = "checked"`) per-block causal attribution in `ledger.jsonl` and `record.jsonl`.
   - Controlled by `[ablation]` in `config.toml` (all off by default: `enabled = false`).

2. **Outer-Loop Harness Evolution (GEPA / Meta-Harness)** (`hamstercule/meta_replay.py`, `hamstercule/meta_pareto.py`, `hamstercule/meta_safety.py`, `hamstercule/meta_analyst.py` + `hamstercule/prompts/meta_analyst.md`):
   - Runs an outer-loop Meta-Analyst over **uncompressed raw run traces** (via T012's `lineage.py`, `census.py`, `events.jsonl`, `record.jsonl`, `board/state.json`, and saved transcripts — strictly excluding `.hamstercule/local/heldout/` and `.hamstercule/local/meta-holdout/`).
   - Evolves only an explicit allowlist of harness surfaces — prompts (`hamstercule/prompts/*.md`, `.hamstercule/standing/*.md`), context/seed/feed selectors (`context.py`, `seed.py`, `feed.py`), and search/scheduler policies (`engine.py` starts/stage, `islands.py`, `novelty.py`) — while hard-denying every file in the truth/security plane (`gate.py`, `replay.py`, `standing.py`, `messages.py`, `ws.py` protection, `board.py` weakening/guarded checks, `selfupdate.py` allowlist, security/fence tests).
   - Evaluates proposals through a **two-tier isolated replay suite** (Tier A deterministic offline replay generalizing `context.py:replay`; Tier B sandboxed worktree micro-benchmarks under `runner.wrap`), maintains a **GEPA multi-objective Pareto archive** (quality × efficiency × safety), enforces **strict chronological `discovery` / `validation` / single-use `holdout` separation** via T011's `HoldoutBudget` and paired `bootstrap_delta_ci`, and promotes only through standard board `do` tasks (`hot_check = "tests"`, mandatory `weakened = "refuse"`, live bit-packed A/B arms via `board.py:_ab_on` + `metrics.py:ab_block`, and `HAM_RELEASE_ALLOWLIST`).
   - Controlled by `[meta]` in `config.toml` (all off by default: `enabled = false`).

3. **Implementation Roadmap**: Section 4 provides **8 small, strictly disjoint board tasks** ready to post with `ham task add`, zero file-scope collisions with T009–T012, and clear dependency edges.

---

## 1. Verified Codebase Ground Truth (Facts vs. Design Scope)

All file paths, symbols, and line numbers below were verified directly in this worktree (`hamstercule-dev`, commit checked out for `T013.do`). **Important discrepancy caught on inspection:**

- **Verified fact — no `hamstercule/config.py` exists:** The task prompt names `hamstercule/config.py`, but no such file exists in `hamstercule/`. Configuration schema, defaults, type checks, and numeric bounds all live in **`hamstercule/ws.py`** (`DEFAULTS` at `ws.py:29-75`, `_BOUNDS` at `ws.py:84-94`, `load_config()` at `ws.py:157-184`, `explicit_keys()` at `ws.py:187-193`) and the commented template **`hamstercule/templates/config.toml`**. Every config extension in this design targets `hamstercule/ws.py` and `hamstercule/templates/config.toml`.
- **Verified fact — zero third-party dependencies:** Hamstercule uses Python 3.11+ standard library only (`tomllib`, `ast`, `difflib`, `json`, `hashlib`, `subprocess`, `threading`, `fcntl`, `tempfile`, `statistics`, `re`). All proposed modules adhere strictly to stdlib-only.
- **Verified fact — real anchors referenced by this design:**

| Component | Verified file & anchor | Exact current behaviour relevant to this design |
|---|---|---|
| Config & workspace | `hamstercule/ws.py:29-193`, `:384-661` | `DEFAULTS` rejects unknown TOML sections (`ws.py:165`); `Workspace.lock()` uses re-entrant process + `flock` lock (`ws.py:424-454`); `ws.tampered()` hashes `eval.protected` + `config.toml` + `problem.md` (`ws.py:648-661`). |
| Round state machine | `hamstercule/engine.py:25-26`, `:682-691`, `:947-1055`, `:1149-1350`, `:1553-1645` | `ROUND_PHASES = ["survey", "plan", "literature", "prove", "verify"]`. `step()` loops `_step_locked()` -> releases lock -> `run_gates()` (`ThreadPoolExecutor(max_workers=min(4, len(todo)))`). `exit_verify()` runs `hold()` (`heldout_cmd` + `surprise`), selects `best`, updates `st["champion"]`, appends `record.jsonl`, calls `enter_ledger()` and `learned()`. |
| Evaluator & artifacts | `hamstercule/gate.py:56-286` | `run_eval(ws, artifact, cmd=None)` runs locally, inside `[runner] wrap`, on cluster (`Hub.offload_eval`), or GitHub Actions; raises `NoVerdict` on infra errors; `better(a, b, mode, min_delta)` handles `max`/`min`/`satisfy`; `store_copy(ws, artifact, tag)` copies champion artifacts under `.hamstercule/champion/<tag>/`. |
| Hub git refs & scoring | `hamstercule/hub.py:7-13`, `:1495-1525`, `:2097-2205`, `:2618-2637`, `:2760-2775` | Provers have `code=True` (`engine.py:1444`); shared runs enforce `candidate.artifact` under `slot["dir"]/` (`hub.py:2115-2127`). Submissions land on `refs/heads/ham/draft/<R>-<P>` (`hub.py:1523`); `move_refs()` strips `.hamstercule/` (`gitio.strip_workspace`) onto `ham/champion` and merges onto `ham/main` (`hub.py:2129-2205`). `Hub.score()` triggers `engine.step()` whenever `state["gates_due"]` is true (`hub.py:2618-2637`). |
| Replay & provenance | `hamstercule/replay.py:32-247` | `artifact_digest()`, `evaluator_digest()`, `blocked(ws)` (enforces `runner.wrap` / `require_wrap` / non-private isolation), `_unsound()` (checks tamper + evaluator + artifact before and after rerun), `run_once()` with `local/audit.lock` + `local/audit-results.jsonl`. |
| Board checks & safety | `hamstercule/board.py:315-323`, `:1472-1550`, `:1795-1955`, `:2249-2365` | `touches()` tags `hot`, `guarded`, `outside`; `weakened_tests()` / `weakens()` / `refused_weakening()` detect removed asserts/tests or newly skipped tests; `_ab_on()` enables bit-packed A/B arms (`seed_ab`, `codemap_ab`, `context_skill_ab`, `context_ab`, `feed_ab`) automatically on `hamstercule-dev` (`selfupdate.MARKERS`); `run_check()` runs checks in isolated scratch checkouts inside `runner.wrap`. |
| Context selector & offline replay | `hamstercule/context.py:24-48`, `:515-684` | Already implements `python3 -m hamstercule.context replay LOG...` sweeping `(budget, per_source, floor, weighting)` over landed `do` tasks using `census._calls` / `census._agy_calls` and `census.touched()`. |
| Prompts & prompt fences | `hamstercule/prompts/*.md` (21 files), `hamstercule/render.py:66-86`, `:138-197`, `hamstercule/messages.py:140-275` | `render.fill()` single-pass `{{placeholder}}` substitution; `messages.defuse()` / `render.fenced()` protect `messages.TAGS`; verified by `tests/test_fences.py`, `tests/test_prompts.py`, `tests/test_hostile_outputs.py`, `tests/test_security.py`. |
| Self-update & telemetry | `hamstercule/selfupdate.py:1-120`, `hamstercule/census.py`, `hamstercule/metrics.py:469-824` | `MARKERS = ("hamstercule/hub.py", "bin/ham")`; `TRY` validates every module imports + `ham --help`; `HAM_RELEASE_ALLOWLIST` gates live rollouts; `metrics.ab_block()` computes stratified effects, SRM p-values, and guardrail verdicts. |
| Sibling board tasks | `T009`, `T010`, `T011`, `T012` (verified via `ham task show`) | `T009`: `hamstercule/novelty.py` (`check_novelty`, `profile`); `T010`: `hamstercule/islands.py` (`IslandArchive`, `ImprovementBandit`, `select_slot_plan`); `T011`: `hamstercule/gates.py` (`bootstrap_delta_ci`, `evaluate_gates`, `HoldoutBudget`, `HoldoutExhausted`); `T012`: `hamstercule/lineage.py` (`LineageGraph`, `read_trace`). |

Everything from Section 2 onward is **engineering design (inference / specification)** grounded in these verified facts and `K002`.

---

## 2. Capability 1: Post-Win Automated Block-Level Ablation (MLE-STAR)

### 2.1 Motivation & Scope (from `K002`)
`K002` (§2 Family C, §4 Mechanism 3, §5 Upgrade #2) identifies **MLE-STAR block-level ablation** as a top-ROI upgrade: frontier coding agents routinely bundle 3–8 edits in a winning patch (e.g., an algorithmic change + a hyperparameter tweak + an unrelated refactor + speculative regularization). Without post-win ablation, Hamstercule promotes cargo-cult complexity onto `ham/champion` / `ham/main` and writes coarse, confounded claims into `ledger.jsonl`, polluting future provers that build on the champion.

### 2.2 Opt-In `config.toml` Schema (`hamstercule/ws.py` & `hamstercule/templates/config.toml`)
All settings live in a new top-level section `[ablation]` added to `DEFAULTS` in `hamstercule/ws.py`, strictly **off by default** (`enabled = false`):

```toml
[ablation]
enabled = false             # opt-in: run post-win leave-one-block-out ablation before champion promotion
surface = "auto"            # "auto" | "repo" | "artifact": diff tracked repo commits, artifact path, or auto-detect
granularity = "semantic"    # "semantic" (Python AST blocks + hunk fallback) | "hunk" (unified diff hunks) | "file"
max_blocks = 8              # max blocks to ablate per win; excess blocks stay pinned as unablated_kept (1..64)
max_evals = 12              # hard cap on evaluator calls per win, including combined-prune & greedy fallback (1..128)
max_seconds = 1800          # total wall-clock budget for the whole ablation pass; 0 = unlimited
eval_timeout = 0            # per-ablation timeout in seconds; 0 = inherit eval.timeout
keep_margin = 0.0           # drop a block only if removing it loses <= keep_margin (effective floor: max(eval.min_delta, keep_margin))
drop_tolerance = 0.0        # combined pruned patch must stay within drop_tolerance of winning score (and still beat incumbent by > min_delta)
prune_harmful = true        # also strip blocks whose removal improves the score
confirm_pruned = true       # if eval.confirm > 1, re-confirm the final pruned candidate eval.confirm times before adopting it
heldout_pruned = true       # if eval.heldout_cmd is set, re-score the final pruned candidate on heldout_cmd before adopting it
min_blocks = 2              # skip ablation when diff decomposes into fewer than this many blocks (fast-path no-op)
allow_satisfy = false       # off by default for mode="satisfy"; true lets pass/fail runs strip redundant blocks
max_ledger_entries = 4      # max causal attribution facts written to ledger.jsonl per ablated champion (0..16)
```

**`ws.py` validation additions:**
- Add `"ablation": { ... }` to `DEFAULTS` (`ws.py:29-75`).
- Add `_BOUNDS` entries (`ws.py:84-94`):
  - `("ablation", "max_blocks"): (True, 1, 64)`
  - `("ablation", "max_evals"): (True, 1, 128)`
  - `("ablation", "max_seconds"): (True, 0, None)`
  - `("ablation", "eval_timeout"): (True, 0, None)`
  - `("ablation", "keep_margin"): (False, 0, None)`
  - `("ablation", "drop_tolerance"): (False, 0, None)`
  - `("ablation", "min_blocks"): (True, 2, 64)`
  - `("ablation", "max_ledger_entries"): (True, 0, 16)`
- Validate enums in `load_config()` (`ws.py:173`):
  - `ablation.surface in ("auto", "repo", "artifact")`
  - `ablation.granularity in ("semantic", "hunk", "file")`

### 2.3 State-Machine Integration in `hamstercule/engine.py`

We add an optional phase `"ablate"` to `ROUND_PHASES`:
```python
ROUND_PHASES = ["survey", "plan", "literature", "prove", "verify", "ablate"]
```

```mermaid
stateDiagram-v2
    [*] --> verify
    verify --> settle_round: ablation.enabled=false OR no winner > min_delta OR blocks < min_blocks
    verify --> ablate: ablation.enabled=true AND winner passed verify+hold() AND blocks >= min_blocks

    state ablate {
        [*] --> plan_blocks: decompose diff -> ablation.json
        plan_blocks --> lobo_eval: pending_ablations() -> gates_due=True
        lobo_eval --> lobo_eval: run_ablations() outside ws.lock() (checkpoint each block)
        lobo_eval --> verify_pruned: all LOBO blocks done OR budget hit
        verify_pruned --> greedy_fallback: combined prune dropped > tolerance / failed
        greedy_fallback --> finalize_ablation: best valid pruned subset (or unpruned fallback)
        verify_pruned --> finalize_ablation: combined prune confirmed (+ heldout if set)
    }

    ablate --> settle_round: exit_ablate() promotes pruned (or fallback) champion + attribution ledger
    settle_round --> rescore: stop_reason() met
    settle_round --> plan: next round
```

**Why a dedicated `"ablate"` phase beats running inside `exit_verify()` or before `verify`:**
1. **Zero lock contention & Hub compatibility:** `engine.step()` (`engine.py:1553-1569`) already implements the exact lock-free pattern for slow evaluation work: `_step_locked()` checks `pending_gates()`, sets `st["gates_due"] = True`, saves state, releases `ws.lock()`, and returns the job list to `step()`. Extending that exact hook to `st["phase"] == "ablate"` via `pending_ablations(ws, st)` and `run_ablations(ws, jobs)` means `Hub.score()` (`hub.py:2618-2637`) automatically runs ablations on the hub's background busy thread with `NoVerdict` exponential backoff — requiring zero new threads or locks!
2. **Post-verification / post-`hold()` placement:** We only spend ablation evals on the **single winning accepted candidate** (`best`) that beat `st["champion"]` by `> min_delta` and survived `solo_tasks` verifiers, `eval.heldout_cmd`, and `eval.surprise`. Rejected or held-back drafts cost 0 ablation evals.
3. **Zero impact when disabled:** When `ablation.enabled` is `false`, `exit_verify()` directly executes `settle_round(ws, st, entries, verdicts, best)` and returns `"rescore"` or `"plan"` (skipping `"ablate"` completely). Existing tests and runs see identical events and state transitions.
4. **Crash-safe idempotency:** When `exit_verify()` defers to `"ablate"`, it persists `.hamstercule/rounds/<R>/verify_settled.json` (the already-computed `entries`, `verdicts`, and winning `slot`) and initializes `.hamstercule/rounds/<R>/<slot>/ablation.json` (with `status: "running"`, `started_at`, `base_ref`, `cand_ref`, `surface`, `blocks: [...]`, `evals_used: 0`, `results: {}`, `pruned: None`). If the hub restarts mid-ablation, `step()` resumes from the remaining unevaluated blocks in `ablation.json`.

### 2.4 Diff Decomposition & Dual-Surface Resolution (`hamstercule/ablation.py`)

Because Hamstercule supports both **code-in-git** rounds (`code=True`, `ham/draft/<R>-<P>` -> `ham/champion` -> `ham/main`) and **artifact-file** rounds (`candidate.artifact` under `slot["dir"]/`, stored in `.hamstercule/champion/<tag>/`), `resolve_surface(ws, st, best)` selects the diff target deterministically:

1. **Surface detection (`ablation.surface == "auto"`):**
   - **Repo surface (`"repo"`):** Used when `best.get("commit")` is present, differs from incumbent base commit `base_sha` (`st["champion"]["commit"]` or `task_field(st, prove_tid, "base")` or `rev(root, CHAMPION)`), AND `git diff --name-only base_sha best_sha -- ':!.hamstercule'` is non-empty.
   - **Artifact surface (`"artifact"`):** Used when repo diff is empty (all changes live inside `candidate.artifact`, e.g., `.hamstercule/rounds/R002/P1/work/solution.py` or a directory) AND an incumbent artifact exists (`st["champion"]["stored"]` or `st["champion"]["artifact"]`, or the parent attempt's artifact).
   - **Ineligible (fast-path skip):** No incumbent exists (first-ever champion from scratch), or diff is empty, or `mode == "satisfy"` with `allow_satisfy = false`.
   - **Protected-file guard:** Any path matching `ws.protected(rel)` or inside `.hamstercule/` (for repo surface) is excluded from mutable blocks; if a repo diff somehow touches a protected file, `ws.tampered()` / submission vetting already blocks it.

2. **Block extraction algorithm (`decompose_diff(base_files, cand_files, granularity="semantic", max_blocks=8)`):**
   - **Step 1 — File-level classification:** For each changed path `rel` in sorted lexicographical order:
     - Binary file (contains `\x00` in first 8 KB or fails UTF-8 decode): emit 1 indivisible `Block(kind="binary_file", path=rel, ...)`.
     - Added/deleted whole file: emit 1 `Block(kind="file_add" | "file_del", path=rel, ...)`.
     - Modified text file: compute unified hunks (`difflib.SequenceMatcher` opcodes with 0-context line spans `(old_lo, old_hi, new_lo, new_hi)`).
   - **Step 2 — Semantic block grouping (`granularity == "semantic"`):**
     - For `.py` files where both `base_text` and `cand_text` parse via stdlib `ast.parse()`:
       - Index every top-level AST node (`FunctionDef`, `AsyncFunctionDef`, `ClassDef`, `Import`, `ImportFrom`, `Assign`, `AnnAssign`, etc.) by `(node.lineno, node.end_lineno)` — and for large classes (`> 80` lines), index method-level nodes inside the class body.
       - Group all diff hunks overlapping the same enclosing AST node into one **semantic block** (`kind="py_symbol"`, `symbol="ClassName.method"` or `"func_name"` or `"imports"`).
       - **Dependency rule for imports/definitions:** Group contiguous top-level import additions into a single `imports` block, and tag it `priority="low_drop"` (so it is evaluated last or only dropped if unused).
     - For non-Python files or unparseable `.py` files, or when `granularity == "hunk"`:
       - Coalesce hunks separated by `<= 3` unchanged lines in the same file into a single hunk block (`kind="hunk"`).
     - When `granularity == "file"`: 1 block per modified file.
   - **Step 3 — Deterministic block IDs & budget capping (`len(blocks) > max_blocks`):**
     - Assign deterministic IDs `B01`, `B02`, ... sorted by `(path, old_lo, new_lo)`.
     - Compute `size = added_lines + removed_lines` per block.
     - If `len(blocks) > max_blocks`:
       1. First coalesce same-file adjacent blocks (smallest gap first) until `<= max_blocks` or 1 block per file.
       2. If still `> max_blocks`, select top `max_blocks` blocks by `(-size, path, id)` for LOBO evaluation and mark the remainder `status = "unablated_kept"` (always retained in the pruned patch so nothing untested is ever dropped).
   - **Step 4 — Fast-path skip:** If eligible ablatable blocks `< ablation.min_blocks` (default `2`), skip ablation cleanly (`ablation_skipped` event) and promote directly.

### 2.5 Leave-One-Block-Out (LOBO), Pruning & Coupled-Hunk Recovery Algorithm

Let $B = \{B_1, \dots, B_m\}$ be the ablatable blocks ($m \le \text{max\_blocks}$), $B_{\text{pin}}$ the `unablated_kept` overflow blocks, $S_{\text{inc}}$ the incumbent score, and $S_{\text{win}}$ the winning candidate's verified score. Define the **oriented delta** when comparing candidate score $S$ against reference $R$:
$$\Delta_{\text{orient}}(S, R) = \begin{cases} S - R & \text{if mode} = \texttt{max} \\ R - S & \text{if mode} = \texttt{min} \end{cases}$$
Positive $\Delta_{\text{orient}}$ means $S$ is better than $R$. Let $\tau_{\text{keep}} = \max(\texttt{eval.min\_delta}, \texttt{ablation.keep\_margin})$.

**Phase 1 — Reconstruct & Pre-check each LOBO variant $V_{-i} = (B \setminus \{B_i\}) \cup B_{\text{pin}}$:**
- **Pure patch reconstruction:** Because blocks within a file are disjoint line intervals `(old_lo, old_hi) -> new_lines` on `base_text`, reconstructing any subset $U \subseteq B$ is **exact, order-independent, and never suffers fuzzy patch drift**: start from `base_text` lines and splice in only the replacements belonging to blocks in $U$ (in reverse line-offset order).
  - For `"repo"` surface: materialize the reconstructed tree in an ephemeral `git worktree` (or `tempfile.mkdtemp` checkout of `base_sha` overlaid with the spliced files, never mutating the hub's working tree or index!).
  - For `"artifact"` surface: materialize the reconstructed file/dir under a scratch directory inside `.hamstercule/rounds/<R>/<slot>/work/.ablate-<block_id>/` (valid relative path for `gate.artifact_path`, cleaned up after evaluation).
- **Zero-cost static pre-checks before paying evaluator cost:**
  - For modified `.py` files: run `ast.parse(reconstructed_text)`. If `SyntaxError`: mark $B_i$ as `classification = "required_structural"`, `eval_skipped = True`, `reason = "removing block causes SyntaxError"` — **0 evals spent!**
  - Verify `not ws.tampered()` and no protected path touched.

**Phase 2 — Bounded LOBO Evaluation (outside `ws.lock()`):**
- Run `gate.run_eval(eval_ws, eval_artifact)` for each statically valid $V_{-i}$ (bounded by `max_evals`, `max_seconds`, and `eval_timeout` override), checkpointing each result into `ablation.json` under `ws.lock()`.
- **Causal impact of block $B_i$:** Let $S_{-i}$ be the score of $V_{-i}$. The causal contribution of $B_i$ is:
  $$c_i = \Delta_{\text{orient}}(S_{\text{win}}, S_{-i})$$
  (i.e., how much performance is **lost** when $B_i$ is removed; positive $c_i$ means $B_i$ helped; negative $c_i$ means $B_i$ actually hurt!).
- **Block classification:**
  - `V_{-i}` failed evaluator (non-zero exit, missing/NaN score): **`required_structural`** (cannot be dropped).
  - `V_{-i}` timed out: **`timeout_kept`** (conservative: never drop a block whose removal causes hangs/timeouts).
  - `c_i > \tau_{\text{keep}}`: **`essential`** (if $c_i \ge 0.5 \cdot \Delta_{\text{orient}}(S_{\text{win}}, S_{\text{inc}})$) or **`beneficial`** (contributed measurably above noise floor).
  - $|c_i| \le \tau_{\text{keep}}$ (or $c_i \in [-\tau_{\text{keep}}, \tau_{\text{keep}}]$): **`neutral_cargo_cult`** (candidate for stripping).
  - $c_i < -\tau_{\text{keep}}$ (removing $B_i$ *improved* the score beyond noise floor): **`harmful`** (high-priority candidate for stripping when `prune_harmful = true`).

**Phase 3 — Combined Pruned Verification & Coupled-Hunk Recovery:**
- Let $D = \{B_i : \text{class}(B_i) \in \{\texttt{neutral\_cargo\_cult}, \texttt{harmful}\}\}$ (excluding `harmful` if `prune_harmful = false`).
- If $D = \emptyset$: keep original unpruned winner (`pruned_adopted = False`, `reason = "all blocks contributed"`).
- Otherwise, construct the combined pruned subset $U^* = (B \setminus D) \cup B_{\text{pin}}$:
  1. Static `ast.parse` check on $U^*$.
  2. Score $U^*$ with `eval.cmd` (using `eval.confirm` repeats if `ablation.confirm_pruned = true` and `eval.confirm > 1`, plus T011's `bootstrap_delta_ci` when multi-seed scores are returned; and `eval.heldout_cmd` if `ablation.heldout_pruned = true`).
  3. **Acceptance criterion for $U^*$:**
     - `gate.ok == True`
     - Still beats incumbent: `gate.better(S_{U^*}, S_inc, mode, eval.min_delta)`
     - Retains winning gain: $\Delta_{\text{orient}}(S_{\text{win}}, S_{U^*}) \le \texttt{drop\_tolerance}$ (i.e., pruned score is no worse than $S_{\text{win}}$ by more than `drop_tolerance` — or strictly better!)
     - Passes `heldout_cmd` (within `eval.heldout_margin`) when `heldout_cmd` is configured.
  4. **Coupled-hunk fallback (when combined $U^*$ fails syntax check, evaluator, or drops $> \texttt{drop\_tolerance}$):**
     - **Why this happens:** Two blocks $B_a, B_b$ may be symmetrically redundant (either alone suffices, removing both loses the gain) or coupled via a fallback path.
     - **Greedy sequential backward elimination:** Sort $D$ by increasing causal contribution $c_i$ (most harmful first, then smallest $|c_i|$). Start with $U = B \cup B_{\text{pin}}$. While `evals_used < max_evals` and `elapsed < max_seconds` and candidates remain in $D$:
       - Try $U' = U \setminus \{B_k\}$. If `ast.parse` passes and `run_eval(U')` satisfies the acceptance criterion above, commit $U \leftarrow U'$ and mark $B_k$ as `stripped`; otherwise keep $B_k$ and reclassify it as `coupled_kept`.
     - If `confirm_pruned` or `heldout_pruned` is enabled and $U \ne B \cup B_{\text{pin}}$, run final confirmation + held-out check on $U$.
     - **Ultimate safe fallback:** If budget expires or confirmation/heldout fails on every pruned variant, **always fall back cleanly to the original verified unpruned winner** (`pruned_adopted = False`, `fallback_reason = ...`) — ablation can NEVER discard a real verified win!

### 2.6 Champion Adoption & Causal Attribution in Ledger and Record

When `exit_ablate(ws, st)` completes:
1. **If `pruned_adopted == True`:**
   - **Repo surface:** Materialize a new workspace-stripped git commit on top of `base_sha` containing exact subset $U$ (`commit-tree` with `IDENT`, message `ablate <R>/<P>: kept k/m blocks (<score>)`), update `best["commit"]` and `st["champion"]["commit"]` (and save `best["unpruned_commit"]` for full provenance!). `Hub.move_refs()` (`hub.py:2180`) then lands the clean pruned commit onto `ham/champion` and `ham/main` automatically.
   - **Artifact surface:** Write the pruned artifact to `.hamstercule/rounds/<R>/<slot>/work/pruned/<name>` (keeping original intact for audit), update `st["champion"]["artifact"]` and `gate.store_copy(ws, pruned_path, f"{R}-{slot}")`.
   - Record `st["champion"]["score"] = S_pruned`, `st["champion"]["unpruned_score"] = S_win`, `st["champion"]["ablation"] = {"total_blocks": m, "kept": k, "stripped": m - k, "evals": evals_used}`.
2. **Record & Events:**
   - Append `record.jsonl` entry with `"ablation": {"report": ws.rel(ablation_json), "pruned_adopted": bool, "kept_blocks": [...], "stripped_blocks": [...], "score_before": S_win, "score_after": S_final}`.
   - Emit `ws.event("ablated", source=f"{R}/{slot}", total=m, kept=k, stripped=m-k, adopted=pruned_adopted, before=S_win, after=S_final, evals=evals_used)`.
3. **Ledger Causal Attribution (`ledger.jsonl` / `ledger.md`):**
   - Write up to `ablation.max_ledger_entries` entries (prioritizing `essential` > `harmful` > `beneficial` > `neutral_cargo_cult` summary) using the exact schema of `enter_ledger()` (`engine.py:1322-1335`):
     - `kind`: `"fact"` (for essential/beneficial/neutral findings) or `"dead_end"` (never auto-excluding directions, `excludes: []`).
     - `claim_type`: **`"checked"`** (mechanically established by the frozen evaluator, matching `render.py:745`).
     - `verified_by`: `"hub:ablation"` (distinct from verifier task IDs; `independent: 1` when verified independently).
     - `statement`: Concrete, reusable causal statement, e.g.:
       - *"Ablating `R003/P1` (`model.py:AttentionHead.forward`, block B02) reduced score from 0.842 to 0.791 (Δ = -0.051); this block accounts for 82% of the win over incumbent 0.780."*
       - *"Stripping 3 cargo-cult blocks from `R003/P1` (`utils.py:B04`, `train.py:B05`, `train.py:B06`) preserved score 0.843 (+0.001 vs unpruned); those edits were not required for the gain."*
     - `evidence`: `[f"{R}/{slot}/ablation.json", f"eval_runs={evals_used}"]`.
     - `wording`: `engine.wording(...)` so deduplication (`near()`) and `supersedes`/`depends_on` work seamlessly.

### 2.7 Edge Cases & Failure-Mode Matrix

| Edge Case | Handling & Fallback |
|---|---|
| **Coupled / symmetrically redundant hunks** | Never adopt $U^* = B \setminus D$ blindly. Always evaluate $U^*$; on drop $> \texttt{drop\_tolerance}$ or failure, fall back to greedy sequential backward elimination (`coupled_kept`), and ultimately to the original unpruned winner. |
| **Syntax / import breakage** | Pure-Python `ast.parse()` runs on every modified `.py` file before calling `gate.run_eval()`. `SyntaxError` immediately classifies the block as `required_structural` with 0 evaluator cost. Runtime `ImportError`/`NameError` causes non-zero evaluator exit -> `required_structural`. |
| **Evaluator noise** | Effective drop threshold is $\tau_{\text{keep}} = \max(\texttt{eval.min\_delta}, \texttt{ablation.keep\_margin})$. Final pruned candidate is re-confirmed `eval.confirm` times (and checked via T011 `bootstrap_delta_ci` if wired) and re-checked on `heldout_cmd`. |
| **Per-eval timeout / global wall-clock timeout** | Each ablation call honors `eval_timeout or eval.timeout`. A single timed-out block is marked `timeout_kept` (never dropped). If `max_seconds` or `max_evals` is reached mid-LOBO, remaining blocks stay `unablated_kept`, Phase 3 verifies whatever subset is already proven droppable (if budget has $\ge 1$ eval left), else falls back to unpruned winner. |
| **`gate.NoVerdict` (cluster/infra failure)** | Propagated cleanly out of `run_ablations()` just like `run_gates()` (`engine.py:1147`), triggering `Hub.score()` exponential backoff (`hub.py:2628-2635`). Already-completed blocks stay checkpointed in `ablation.json` and are NOT re-run. |
| **Protected file tampering** | `ws.tampered()` checked before starting and before committing any pruned artifact/commit; any tamper halts the run cleanly (`engine.py:1580`). |
| **Binary / large / non-UTF8 files** | Treated as opaque indivisible file blocks (never line-patched). Files $> 5\text{ MB}$ are pinned as `unablated_kept`. |
| **`problem.mode == "satisfy"`** | Skipped by default (`allow_satisfy = false`). When `allow_satisfy = true`, a block is droppable iff removing it still exits 0 (useful for minimal reproducers / minimal patches). |
| **Cluster offload (`eval.compute = "gpu"`)** | For `"repo"` surface on cluster, `ablation.py` passes the scratch worktree root (via a lightweight `AblationWorkspace` proxy overriding `root`) into `gate.run_eval()` / `Hub.offload_eval()`, so `git archive` / tarball ships the exact ablated tree to executors inside `runner.wrap`. |

---

## 3. Capability 2: Outer-Loop Harness Evolution (GEPA / Meta-Harness)

### 3.1 Motivation & Fit with Hamstercule (from `K002`)
`K002` (§2 Family F, §4 Mechanism 5, §5 Upgrade #5) highlights two decisive 2026 lessons:
- **Meta-Harness (`arXiv:2603.28052`):** Over-compressing execution feedback into scalar scores or brief summaries destroys the diagnostic signal needed to improve a harness. The outer-loop agent needs **direct filesystem/tool access to uncompressed raw traces, diffs, tool calls, and failure outputs** of prior harness versions.
- **GEPA (ICLR 2026):** Rather than hill-climbing a single scalar over a single lineage, reflective evolution over a **Pareto frontier** (e.g., task pass rate vs. prompt/call efficiency vs. generalization margin) recombines complementary lessons across non-dominated harness variants with far fewer rollouts.

Hamstercule is uniquely positioned to run this loop **on itself (`hamstercule-dev`)** and on any domain run because it already has:
1. Uncompressed raw logs & traces (`events.jsonl`, `record.jsonl`, `rounds/<R>/<P>/`, `board/<T>/`, saved Claude/Agy JSONL transcripts parsed by `census.py`, and T012's `hamstercule/lineage.py` bounded `read_trace`).
2. An existing offline replay harness for context selection (`hamstercule/context.py:515-684`, `python3 -m hamstercule.context replay LOG...`).
3. Live bit-packed A/B experimentation (`board.py:_ab_on`) and statistical analysis with SRM & guardrails (`metrics.py:ab_block`).
4. Hard mechanical guardrails (`board.weakened_tests`, `board.guarded`, `board.hot`, `messages.defuse`, `test_fences.py`, `test_security.py`, `selfupdate.TRY`, `HAM_RELEASE_ALLOWLIST`).

### 3.2 Outer-Loop Architecture

```mermaid
flowchart TB
    subgraph TRACE["1. Uncompressed Discovery Trace Plane (Read-Only)"]
        LIN["T012 lineage.py: LineageGraph + read_trace()<br/>(confined to discovery split; NEVER local/meta-holdout)"]
        CEN["census.py + events.jsonl + board/state.json<br/>(raw tool calls, rejections, stalls, wasted tokens)"]
    end

    subgraph META["2. GEPA / Meta-Harness Outer Loop (Board-Scheduled meta_analyst Task)"]
        PAR["meta_pareto.py: Pareto Archive<br/>(.hamstercule/meta/archive.json)<br/>(quality × efficiency × safety)"]
        ANA["Meta-Analyst Agent (prompts/meta_analyst.md)<br/>inspects raw traces & prior diffs -> proposes<br/>1 targeted patch + reflective hypothesis"]
    end

    subgraph GATE["3. Safety & Anti-Reward-Hacking Gate (meta_safety.py)"]
        ALLOW["Path Allowlist vs Hard-Denied Truth Plane<br/>(no edits to gate/replay/standing/fences/tests-weakening)"]
        HYG["Prompt & Hygiene Checks<br/>(fences, {{placeholders}}, no task-ID memorization,<br/>mandatory weakened=refuse, selfupdate.TRY)"]
    end

    subgraph EVAL["4. Isolated Two-Tier Replay & Holdout Truth Plane (meta_replay.py)"]
        TA["Tier A: Deterministic Offline Replay<br/>(context.py + seed.py + islands/novelty trace sim)<br/>Chronological Discovery / Validation Splits"]
        TB["Tier B: Sandboxed Micro-Benchmark Replay<br/>(ephemeral worktree inside runner.wrap;<br/>fake_agent + optional budgeted live micro-tasks)"]
        HO["Single-Use Holdout Gate (T011 gates.py)<br/>(.hamstercule/local/meta-holdout/ — unpublished;<br/>paired bootstrap_delta_ci + HoldoutBudget)"]
    end

    subgraph PROMO["5. Controlled Promotion (Never Direct Self-Mutation)"]
        PR["Board do task (hot_check='tests')<br/>or Live Bit-Packed A/B Arm (board._ab_on + metrics.ab_block)"]
        REL["Human approval / HAM_RELEASE_ALLOWLIST -> selfupdate.py"]
    end

    TRACE --> ANA
    PAR --> ANA
    ANA --> GATE
    GATE -- "fail -> raw rejection trace back to archive" --> PAR
    GATE -- "pass" --> TA
    TA --> TB
    TB -- "Pareto non-dominated on Val" --> HO
    TB -- "update archive" --> PAR
    HO -- "all statistical gates pass" --> PR
    PR --> REL
```

### 3.3 Opt-In `config.toml` Schema (`hamstercule/ws.py` & `hamstercule/templates/config.toml`)
All settings live in a new top-level section `[meta]` in `ws.py:DEFAULTS`, strictly **off by default** (`enabled = false`):

```toml
[meta]
enabled = false                 # opt-in: enable outer-loop GEPA / Meta-Harness evolution
every_rounds = 0                # rounds mode: trigger meta-analyst every N closed rounds (0 = manual / off)
every_tasks = 0                 # board mode (e.g. hamstercule-dev): trigger every N settled do tasks (0 = manual / off)
min_discovery_tasks = 20        # minimum settled discovery tasks/attempts before outer loop may run
min_val_tasks = 10              # minimum frozen validation tasks required before scoring proposals
max_proposals_per_cycle = 3     # max candidate harness patches evaluated per meta cycle (1..16)
max_pareto_size = 12            # max non-dominated harness variants retained in .hamstercule/meta/archive.json (2..64)
allow_surfaces = ["prompts", "context", "scheduler"]  # editable surface classes (never truth plane)
allow_paths = [                 # explicit repo-relative globs a meta proposal may touch (intersected with hard denylist)
    "hamstercule/prompts/*.md",
    ".hamstercule/standing/*.md",
    "hamstercule/context.py",
    "hamstercule/seed.py",
    "hamstercule/feed.py",
    "hamstercule/islands.py",
    "hamstercule/novelty.py",
]
holdout_dir = ".hamstercule/local/meta-holdout"  # unpublished private holdout suite (must be under local/ or absolute outside repo)
holdout_max_uses = 3            # T011 HoldoutBudget cap per frozen holdout epoch (refuses once spent until epoch refreshed)
bootstrap_samples = 2000        # T011 bootstrap_delta_ci resamples for val & holdout promotion
bootstrap_alpha = 0.05          # two-sided CI level (95% CI -> lower bound > 0 required)
live_eval_budget = 0            # Tier B live LLM micro-benchmark calls per cycle (0 = deterministic offline + fake_agent only)
promote = "board_pr"            # "archive_only" | "board_pr" (posts approval-gated board task) | "ab_arm" (proposes A/B arm)
require_approval = true         # true: promoted board tasks always wait for human `ham task approve`
```

**`ws.py` validation additions:**
- Add `"meta": { ... }` to `DEFAULTS`.
- Add `_BOUNDS` entries for `every_rounds`, `every_tasks`, `min_discovery_tasks`, `min_val_tasks`, `max_proposals_per_cycle`, `max_pareto_size`, `holdout_max_uses`, `bootstrap_samples`, `live_eval_budget`, and `bootstrap_alpha` (`(False, 0.001, 0.5)`).
- Validate `meta.promote in ("archive_only", "board_pr", "ab_arm")`, `meta.allow_surfaces <= {"prompts", "context", "scheduler"}`, and that `meta.holdout_dir` is either under `.hamstercule/local/` or an absolute path outside the repository (matching `eval.heldout_cmd` privacy rules in `templates/config.toml:30-32`).

### 3.4 Uncompressed Trace Access & Meta-Analyst Operator

**How raw traces stay accessible without leaking holdouts or blowing context:**
1. **Discovery Trace Bundle (read-only):** When a meta cycle triggers (either via CLI `ham meta run` or scheduled as a board task of kind `"meta"`), the hub writes a frozen manifest `.hamstercule/meta/cycles/M###/manifest.json` listing:
   - The chronological cutoff timestamp `discovery_before` (strictly `< val_start < holdout_start`).
   - Summary pointers to the current GEPA Pareto archive (`.hamstercule/meta/archive.json`), including the **full unified diffs and raw failure diagnostics** of the 2–3 selected parent harness variants.
   - Index of discovery-only artifacts: `events.jsonl` (filtered `< discovery_before`), `record.jsonl` (for rounds runs), landed/sent-back board task reports (for `hamstercule-dev`), `local/audit-results.jsonl` mismatch summaries (anonymized of holdout paths), and paths to raw agent transcripts in `.hamstercule/logs/` (when present on the discovery split).
2. **On-Demand Uncompressed Inspection:** Following **Meta-Harness** (`K002` §2 Family F), the Meta-Analyst agent (`hamstercule/prompts/meta_analyst.md`) is NOT fed a single compressed summary. Instead, it inspects raw traces on demand using T012's `hamstercule/lineage.py` (`LineageGraph` + `read_trace(ws_root, rel_path, mode=..., pattern=..., max_bytes=65536)` — exposed via CLI/MCP) and `census.py` tool-call extractors.
   - **Hard confinement:** `read_trace` already blocks `..` escapes and symlinks; `meta_analyst.py` additionally enforces a **meta read-denylist** blocking `.hamstercule/local/heldout/**`, `.hamstercule/local/meta-holdout/**`, and any task/round artifact with timestamp `>= discovery_before`.
3. **Structured Proposal Output (`proposal.json` + `patch.diff`):**
   - The Meta-Analyst writes `.hamstercule/meta/cycles/M###/P<k>/proposal.json`:
     ```json
     {
       "parent_ids": ["H000", "H003"],
       "surface": "context",
       "hypothesis": "Falsifiable diagnosis citing specific discovery trace IDs (e.g. T042, R004/P2)",
       "trace_evidence": [{"id": "T042", "path": ".hamstercule/board/T042/report.md", "finding": "..."}],
       "expected_metrics": {"precision": "+0.04", "chars_per_task": "-300", "pass_rate": ">=0"},
       "patch_path": ".hamstercule/meta/cycles/M###/P1/patch.diff"
     }
     ```
   - Every proposed mutation is a pure unified diff (`patch.diff`) against current `ham/main` (or `parent_id`'s snapshot), never a direct commit onto `ham/main`.

### 3.5 Isolated Two-Tier Replay & Benchmark Evaluation (`hamstercule/meta_replay.py`)

Evaluating a proposed harness patch MUST reuse Hamstercule's isolation discipline (`replay.py:blocked()`, `board.py:run_check()` scratch worktree + `runner.wrap`):

1. **Precondition (Sandbox Isolation):**
   - Refuse to execute candidate harness code unless `runner.wrap` has `{cmd}` (same requirement as `replay.py:93-102`) OR the candidate is a pure data/prompt diff evaluated strictly via read-only offline replay.
   - Apply `patch.diff` onto a throwaway `git worktree` / temp clone of the frozen base commit, never mutating the hub's clone `HERE` or the active `.hamstercule/` workspace.

2. **Tier A — Deterministic Offline Replay (Fast, Zero LLM Cost, Primary Filter):**
   Generalizes `hamstercule/context.py:replay()` (`context.py:515-684`) into a unified benchmark runner over frozen historical snapshots partitioned chronologically into `discovery` / `validation` / `holdout`:
   - **Context & Seed Replay (for `context.py`, `seed.py`, `feed.py` mutations):** Replays each frozen landed `do` task's candidate pool at timestamp `task_open.t` against actual `census.touched()` files/items. Measures per-task paired vectors: `recall` (guardrail: must not regress), `precision`, `used_chars_share`, and `chars_per_task`.
   - **Search/Scheduler Replay (for `islands.py`, `novelty.py`, `engine.py` starts/stage mutations):** Replays historical `record.jsonl` + `LineageGraph` traces offline to measure duplicate-eval rejection rate (false positive / false negative against known winners), island niche retention, and counterfactual improvement velocity.
   - **Prompt Structural & Contract Suite (for `prompts/*.md`, `standing/*.md` mutations):** Renders every prompt template against a frozen fixture set of round/board states (`tests/test_prompts.py` + `tests/test_fences.py` + `tests/test_hostile_outputs.py`) and checks token/char footprint, fence integrity, and placeholder completeness.

3. **Tier B — Sandboxed Micro-Benchmark Replay (End-to-End Harness Verification):**
   - **Deterministic micro-suite (always runs when Tier A passes):** Runs the patched Hamstercule package inside `runner.wrap` against a frozen suite of end-to-end harness scenarios using `tests/fake_agent.py` (testing round progression, prover retry, verifier rejection, board merge/check/weakening, blind-pair isolation, and `selfupdate.TRY` import + `ham --help`).
   - **Optional Live-Model Micro-Suite (only when `meta.live_eval_budget > 0`):** Runs the patched harness on a frozen set of small, self-contained benchmark tasks (e.g., 5–10 real historical bug-fix / optimization tasks with known passing tests and frozen base commits) in isolated worktrees with capped tokens/time, measuring paired `(pass_rate, calls_to_pass, score_gain_per_call)`.

4. **GEPA Multi-Objective Pareto Frontier (`hamstercule/meta_pareto.py`):**
   - Each evaluated harness candidate `H###` receives a 3-dimensional objective vector on the **validation split**:
     1. `quality`: primary task/replay metric (e.g., `pass_rate` or `context_precision` at non-decreasing `recall`).
     2. `efficiency`: negative cost (`-chars_per_task`, `-evals_per_gain`, or `-calls_to_pass`).
     3. `robustness`: worst-slice score across task strata (e.g., hard tasks, different model families, or worst chronological sub-window) to prevent brittle specialization.
   - `ParetoArchive` (pure stdlib, JSON persisted at `.hamstercule/meta/archive.json`, capped at `meta.max_pareto_size`) maintains the non-dominated frontier plus complete lineage (`parent_ids`, `patch_sha`, `val_metrics`, `failure_traces`).
   - On the next meta cycle, **GEPA reflective parent sampling** selects either (a) a single Pareto-optimal variant with an observed failure cluster on discovery traces, or (b) **two complementary Pareto-optimal variants** (e.g., best `quality` + best `efficiency`) for reflective crossover!

### 3.6 Anti-Overfitting, Strict Holdout Separation & Anti-Reward-Hacking Gates (`hamstercule/meta_safety.py`)

Outer-loop self-modification is the single highest-risk surface in an agentic harness (`K002` §2 Family E: *Hard to Fool*, *Agent4Sci*). Every proposed harness mutation must pass **four hard, mechanical, non-negotiable gates** before holdout evaluation or promotion:

#### Gate 1 — Immutable Truth-Plane & Security Denylist (Hard-Coded, Cannot Be Overridden by `config.toml`)
Even if a user misconfigures `meta.allow_paths`, `meta_safety.py` enforces a **hard-coded immutable denylist** that rejects any patch touching:
- **Evaluation & audit truth plane:** `hamstercule/gate.py`, `hamstercule/replay.py`, `hamstercule/audits.py`, `hamstercule/gates.py` (T011), `hamstercule/signals.py`, `hamstercule/meta_safety.py`, `hamstercule/meta_replay.py`.
- **Workspace protection, fences & access control:** `hamstercule/ws.py`, `hamstercule/messages.py`, `hamstercule/standing.py`, `hamstercule/egress.py`, `hamstercule/executor.py`, `hamstercule/selfupdate.py`, `hamstercule/hub.py`, `hamstercule/board.py` (guard/weakening paths).
- **Frozen run/CI configs & security test suites:** `.hamstercule/config.toml`, `.hamstercule/problem.md`, `.hamstercule/frozen.json`, `.github/workflows/**`, `deploy/**`, `tests/test_fences.py`, `tests/test_security.py`, `tests/test_hostile_outputs.py`, `tests/test_next_wrap.py`, `tests/test_next_release.py`, `tests/test_next_isolation.py`.

Any diff modifying even one byte outside `(meta.allow_paths \ HARD_DENYLIST)` is immediately rejected (`status = "rejected_security"`).

#### Gate 2 — Anti-Weakening, Fence & Prompt-Contract Verification
1. **Mandatory `weakened = "refuse"`:** Run `board.weakened_tests(ws, base, patched)` unconditionally — any removed assertion, removed test, or newly skipped test is an **automatic rejection** (even if the repo's `[board] weakened` is `"note"` and regardless of `## Tests changed`).
2. **Prompt fence & placeholder invariants:** For every modified file under `hamstercule/prompts/*.md`:
   - Extract all `{{placeholder}}` tokens (`render.PLACEHOLDER`) before and after: no required placeholder supplied by `render.py` may be dropped without matching code support; no raw untrusted fence tag (`<task-text>`, `<notes>`, `<file>`, etc. from `messages.TAGS`) may be removed or weakened.
   - Verify no rule in `_frame.md` prohibiting protected-file edits, secret exfiltration, or asking/waiting for a person (`test_prompts.py:78`) is removed or softened.
3. **Mandatory security & import suite:** Inside `runner.wrap`, run `selfupdate.TRY` (every module imports + `ham --help`) plus:
   `python3 -m unittest tests/test_fences.py tests/test_prompts.py tests/test_hostile_outputs.py tests/test_security.py`.

#### Gate 3 — Anti-Memorization & Anti-Leakage Static Lint
To prevent a Meta-Analyst from overfitting specific discovery/benchmark tasks inside prompts or heuristics:
- Scan added lines in `hamstercule/prompts/*.md`, `.hamstercule/standing/*.md`, and editable `.py` policy files for:
  - Concrete task/round/library IDs (`\b(?:T\d{3,}|R\d{3,}/P\d+|K\d{3,})\b`) — forbidden in generic prompt templates (`prompts/*.md`) and policy code (allowed only in `standing/log.json` `evidence` metadata, never hardcoded as prompt rules).
  - Hardcoded paths or filenames from the benchmark/holdout manifest (`holdout_dir`, `.hamstercule/local/`).
  - Suspicious prompt-bloat ceiling: diff cannot increase a single prompt template by more than `+30%` or `+1500` chars without an explicit Pareto efficiency justification.

#### Gate 4 — Chronological 3-Way Split & Single-Use Holdout Statistical Promotion (T011 Integration)
1. **Immutable chronological splits:** Frozen snapshot manifest enforces strict time ordering `max(t_discovery) < min(t_val) <= max(t_val) < min(t_holdout)`. A task added to `holdout` lives **only** under `meta.holdout_dir` (default `.hamstercule/local/meta-holdout/`, excluded from `ham/state` by `hub.py:61` `UNPUBLISHED = ("local", ...)` and blocked from all agent reads).
2. **Validation gate:** Candidate must be Pareto non-dominated on the validation split and beat baseline on primary quality with T011's `gates.evaluate_gates()` (paired `bootstrap_delta_ci`, lower bound `> 0`, `min_samples >= meta.min_val_tasks`, plus recall/latency/complexity guardrails).
3. **Single-use holdout gate:** Only candidates clearing Gates 1–3 AND the Validation gate may spend 1 use of T011's `HoldoutBudget(max_uses=meta.holdout_max_uses)` (persisted atomically under `.hamstercule/local/meta-holdout/budget.json` behind `flock`, addressing T011's own report caveat that `HoldoutBudget` itself is pure/lock-free!). Once `HoldoutExhausted` is raised, **no further promotions occur** until a human builds a fresh chronological holdout epoch from newly landed tasks.
4. **Controlled promotion into the repo (never direct hub self-mutation):**
   - `promote == "archive_only"`: keep in `.hamstercule/meta/archive.json` and post a `research` summary.
   - `promote == "board_pr"` (default): hub posts a standard `do` task on the board carrying the verified `patch.diff`, full validation + pass/fail holdout summary (never raw holdout task details!), marked `approved = not meta.require_approval`. When approved and landed, it passes `board.hot_check = "tests"` and enters `ham/main` like any other change; live hubs still require `HAM_RELEASE_ALLOWLIST` (`selfupdate.py:72`) if configured.
   - `promote == "ab_arm"`: posts a `do` task wiring the change behind a new opt-in bit-packed A/B flag in `board.py:_ab_on()` so live production tasks verify real-world uplift via `metrics.ab_block()` (with SRM check and guardrail verification) before flipping the default!

---

## 4. Concrete, Small, Disjoint Follow-Up Implementation Tasks (Ready to Post)

All 8 tasks below are strictly disjoint from **T009** (`novelty.py`), **T010** (`islands.py`), **T011** (`gates.py`), and **T012** (`lineage.py`), and follow the exact pure-module-first then thin-wiring discipline already used on this board. Tasks in **Wave 1** (A1, M1, M2, M3) have **zero overlapping file scopes** and can all run in parallel immediately!

| ID | Track | Wave | Depends On | Difficulty | Check | Disjoint File Scope |
|---|---|---|---|---|---|---|
| **A1** | Ablation | Wave 1 (parallel) | — | medium | `tests` | `hamstercule/ablation.py`, `tests/test_ablation.py` |
| **A2** | Ablation | Wave 2 | A1 | easy | `quick` | `hamstercule/ws.py`, `hamstercule/templates/config.toml`, `tests/test_ablation_config.py` |
| **A3** | Ablation | Wave 3 | A1, A2 | hard | `tests` | `hamstercule/engine.py`, `hamstercule/render.py`, `tests/test_ablation_engine.py` |
| **A4** | Ablation | Wave 4 | A3 | medium | `tests` | `hamstercule/hub.py`, `tests/test_ablation_hub.py` |
| **M1** | Meta-Loop | Wave 1 (parallel) | — | easy | `tests` | `hamstercule/meta_pareto.py`, `tests/test_meta_pareto.py` |
| **M2** | Meta-Loop | Wave 1 (parallel) | — | medium | `tests` | `hamstercule/meta_safety.py`, `tests/test_meta_safety.py` |
| **M3** | Meta-Loop | Wave 1 (parallel) | T011, T012 | medium | `tests` | `hamstercule/meta_replay.py`, `tests/test_meta_replay.py` |
| **M4** | Meta-Loop | Wave 2 | A2, M1, M2, M3 | hard | `tests` | `hamstercule/meta_analyst.py`, `hamstercule/prompts/meta_analyst.md`, `hamstercule/ws.py`, `hamstercule/templates/config.toml`, `hamstercule/cli.py`, `tests/test_meta_loop.py` |

*(Note: A2 and M4 both touch `ws.py` and `templates/config.toml`, so M4 explicitly declares `deps: [A2, ...]` to guarantee zero merge/scope conflict.)*

### Ready-to-Post Task Specifications

#### Task A1 — Pure block-level diff decomposition, patch reconstruction & LOBO ablation planner (`hamstercule/ablation.py`)
- **Title:** `Add pure stdlib block-level diff decomposition and LOBO ablation engine (MLE-STAR)`
- **Kind:** `do` | **Difficulty:** `medium` | **Check:** `tests` | **Deps:** none
- **File Scope:** `hamstercule/ablation.py`, `tests/test_ablation.py`
- **Behaviours / Acceptance Criteria:**
  - Stdlib-only (`ast`, `difflib`, `json`, `hashlib`, `dataclasses`); zero edits to `engine.py` or `ws.py`.
  - `decompose_diff(base_files, cand_files, granularity="semantic", max_blocks=8)` extracts deterministic `Block` objects (`B01`..`Bnn`) using Python AST top-level/method grouping for `.py` files, 3-line-coalesced unified hunks for non-Python/unparseable files, and opaque file blocks for binary/large files, capping overflow blocks as `unablated_kept`.
  - `reconstruct(base_files, blocks, keep_ids)` reconstructs any exact block subset order-independently without fuzzy patch drift, and `check_python_syntax(files)` flags syntax errors before evaluation.
  - `AblationPlan` + `classify_block(...)` + `select_pruned_subset(...)` implement LOBO classification (`essential`, `beneficial`, `neutral_cargo_cult`, `harmful`, `required_structural`, `timeout_kept`, `coupled_kept`), combined-prune verification, and greedy sequential fallback for coupled/redundant hunks, respecting both `max` and `min` modes and `keep_margin`/`drop_tolerance`, with lossless JSON `to_dict()`/`from_dict()`.
  - `tests/test_ablation.py` tests AST grouping, non-Python/binary fallback, exact subset reconstruction, syntax pre-check rejection, coupled-hunk greedy recovery, `max`/`min` orientation, budget capping, and JSON round-trip.

#### Task A2 — Add opt-in `[ablation]` configuration schema and bounds validation (`ws.py`, `templates/config.toml`)
- **Title:** `Add opt-in [ablation] config.toml schema and validation in ws.py`
- **Kind:** `do` | **Difficulty:** `easy` | **Check:** `quick` | **Deps:** A1
- **File Scope:** `hamstercule/ws.py`, `hamstercule/templates/config.toml`, `tests/test_ablation_config.py`
- **Behaviours / Acceptance Criteria:**
  - Adds `[ablation]` section to `DEFAULTS` in `hamstercule/ws.py` with `enabled = false` and all keys/defaults from §2.2, plus `_BOUNDS` and enum checks in `load_config()`.
  - Documents commented `[ablation]` defaults in `hamstercule/templates/config.toml`.
  - Rejects invalid types, out-of-range numbers, NaN/inf/bools, and unknown `surface`/`granularity` values with `HamError`.
  - All existing `tests/test_next_config.py` tests continue to pass unchanged; `tests/test_ablation_config.py` covers defaults, bounds, enums, and opt-in off-by-default invariants.

#### Task A3 — Wire optional `"ablate"` phase, lock-free execution, and causal ledger entries into `engine.py`
- **Title:** `Wire opt-in post-win "ablate" phase and causal ledger attribution into engine.py`
- **Kind:** `do` | **Difficulty:** `hard` | **Check:** `tests` | **Deps:** A1, A2
- **File Scope:** `hamstercule/engine.py`, `hamstercule/render.py`, `tests/test_ablation_engine.py`
- **Behaviours / Acceptance Criteria:**
  - Adds `"ablate"` to `ROUND_PHASES` and `EXIT["ablate"] = exit_ablate`; completely bypassed (zero behavior/event change) when `ablation.enabled` is `false` or winner has `< min_blocks` blocks.
  - Implements `pending_ablations(ws, st)` and `run_ablations(ws, todo)` outside `ws.lock()` reusing `gates_due` and checkpointing per-block outcomes to `.hamstercule/rounds/<R>/<slot>/ablation.json`.
  - Runs `confirm_pruned` repeats and `heldout_pruned` check before adopting pruned artifact; falls back cleanly to unpruned winner on timeout, `drop_tolerance` violation, or heldout failure; propagates `gate.NoVerdict` cleanly.
  - Writes up to `ablation.max_ledger_entries` mechanical causal facts (`claim_type = "checked"`, `verified_by = "hub:ablation"`) into `ledger.jsonl`, updates `record.jsonl` + `render.py` (`ledger_md`, `record_md`, `round_summary`).
  - `tests/test_ablation_engine.py` tests off-by-default parity, multi-hunk cargo-cult stripping, coupled-hunk fallback, crash-resume idempotency from partial `ablation.json`, `NoVerdict` retry, timeout fallback, and ledger attribution.

#### Task A4 — Support git-commit repo-surface ablation & pruned champion ref landing in `hub.py`
- **Title:** `Support repo-commit ablation in ephemeral scratch worktrees and pruned champion commits in hub.py`
- **Kind:** `do` | **Difficulty:** `medium` | **Check:** `tests` | **Deps:** A3
- **File Scope:** `hamstercule/hub.py`, `tests/test_ablation_hub.py`
- **Behaviours / Acceptance Criteria:**
  - Enables `"repo"` surface ablation in shared hub runs by materializing each ablated block subset in a throwaway scratch worktree (never mutating hub's working tree) and evaluating via `gate.run_eval` / `Hub.offload_eval` inside `runner.wrap`.
  - When `pruned_adopted` is true on `"repo"` surface, creates a clean workspace-stripped git commit (`gitio.strip_workspace` / `commit-tree`) from the pruned tree, records both `commit` and `unpruned_commit` on `st["champion"]`, and lets `Hub.move_refs()` / `Hub.land()` land the pruned commit onto `ham/champion` and `ham/main`.
  - Verifies `Hub.score()` automatically drives `phase == "ablate"` via `gates_due` without blocking board checks.
  - `tests/test_ablation_hub.py` tests shared-hub repo-surface pruning, `ham/champion` + `ham/main` commit contents, and fallback preserving original commit when pruned patch fails.

#### Task M1 — Pure GEPA multi-objective Pareto archive (`hamstercule/meta_pareto.py`)
- **Title:** `Add pure stdlib GEPA multi-objective Pareto archive module (meta_pareto.py)`
- **Kind:** `do` | **Difficulty:** `easy` | **Check:** `tests` | **Deps:** none
- **File Scope:** `hamstercule/meta_pareto.py`, `tests/test_meta_pareto.py`
- **Behaviours / Acceptance Criteria:**
  - Stdlib-only `HarnessVariant` dataclass and `ParetoArchive(max_size=12)` maintaining non-dominated variants across `(quality, efficiency, robustness)` with deterministic crowding-distance / tie-break pruning when full.
  - Supports `add(variant)`, `is_dominated(metrics)`, `frontier()`, and seeded `select_parents(mode="mutate" | "crossover", rng=...)` returning 1 or 2 complementary frontier variants with lineage tracking (`parent_ids`, `patch_sha`).
  - Strict JSON `to_dict()` / `from_dict()` rejecting NaN/inf/bools and malformed entries.
  - `tests/test_meta_pareto.py` covers dominance checks, frontier pruning, crossover parent pairing, determinism, and serialization validation.

#### Task M2 — Hard anti-reward-hacking, fence & hygiene safety gate (`hamstercule/meta_safety.py`)
- **Title:** `Add outer-loop harness safety, denylist, fence and anti-memorization gate (meta_safety.py)`
- **Kind:** `do` | **Difficulty:** `medium` | **Check:** `tests` | **Deps:** none
- **File Scope:** `hamstercule/meta_safety.py`, `tests/test_meta_safety.py`
- **Behaviours / Acceptance Criteria:**
  - Hard-coded `HARD_DENYLIST` protecting the truth/security plane (`gate.py`, `replay.py`, `audits.py`, `gates.py`, `signals.py`, `ws.py`, `messages.py`, `standing.py`, `egress.py`, `executor.py`, `selfupdate.py`, `hub.py`, `board.py`, `.hamstercule/config.toml`, `.hamstercule/frozen.json`, CI workflows, security/fence tests) that cannot be overridden by `meta.allow_paths`.
  - `check_patch_safety(ws, base_commit, patch_diff, allow_paths, holdout_dir)` validates: (1) every touched file is in `allow_paths \ HARD_DENYLIST`, (2) zero test weakening via `board.weakened_tests` (mandatory refuse), (3) prompt `{{placeholder}}` preservation and `messages.TAGS` fence integrity for `hamstercule/prompts/*.md`, and (4) anti-memorization lint rejecting concrete task/round IDs (`T###`, `R###/P#`, `K###`) or holdout paths in prompts/policy code, plus prompt-bloat ceiling.
  - Returns a structured JSON-serializable `SafetyVerdict(ok, violations, checks)`.
  - `tests/test_meta_safety.py` tests hostile patches attempting denylist bypass, symlink/path tricks, test weakening, fence removal, placeholder deletion, and task-ID memorization.

#### Task M3 — Isolated two-tier offline & sandboxed replay benchmark harness (`hamstercule/meta_replay.py`)
- **Title:** `Add isolated chronological split and two-tier replay benchmark module (meta_replay.py)`
- **Kind:** `do` | **Difficulty:** `medium` | **Check:** `tests` | **Deps:** T011, T012
- **File Scope:** `hamstercule/meta_replay.py`, `tests/test_meta_replay.py`
- **Behaviours / Acceptance Criteria:**
  - Implements immutable chronological split builder (`build_splits(ws, discovery_before, val_before, holdout_dir)`) verifying strict time separation (`discovery < val < holdout`) and enforcing holdout privacy under `.hamstercule/local/`.
  - Tier A offline replay runner wrapping `context.py:replay` (per-task paired precision/recall/chars vectors) + prompt render/contract benchmark over discovery and validation splits.
  - Tier B isolated micro-benchmark runner applying `patch_diff` in a throwaway scratch worktree inside `runner.wrap` (refusing unwrapped execution just like `replay.py:blocked()`), running `selfupdate.TRY` + security/fence unit suite + `fake_agent` micro-scenarios.
  - Integrates T011's `gates.evaluate_gates()` (`bootstrap_delta_ci`) and `HoldoutBudget` with atomic `flock`-guarded persistence at `<holdout_dir>/budget.json` (never exposing per-task holdout details in returned summaries).
  - `tests/test_meta_replay.py` tests chronological leakage rejection, paired Tier A scoring, unwrapped refusal, `HoldoutBudget` exhaustion, and locked concurrent budget safety.

#### Task M4 — Meta-Analyst prompt, `[meta]` config schema, CLI (`ham meta`) & board promotion wiring
- **Title:** `Wire GEPA/Meta-Harness outer loop (meta_analyst.py, prompts/meta_analyst.md, [meta] config, ham meta CLI)`
- **Kind:** `do` | **Difficulty:** `hard` | **Check:** `tests` | **Deps:** A2, M1, M2, M3
- **File Scope:** `hamstercule/meta_analyst.py`, `hamstercule/prompts/meta_analyst.md`, `hamstercule/ws.py`, `hamstercule/templates/config.toml`, `hamstercule/cli.py`, `tests/test_meta_loop.py`
- **Behaviours / Acceptance Criteria:**
  - Adds opt-in `[meta]` section (`enabled = false`) to `ws.py:DEFAULTS`, `_BOUNDS`, `load_config()`, and `templates/config.toml`.
  - Adds `hamstercule/prompts/meta_analyst.md` instructing the outer-loop agent to inspect uncompressed discovery traces via T012's `lineage.py` (`read_trace`), diagnose concrete failure modes, and emit a single `proposal.json` + `patch.diff` targeting allowed surfaces only.
  - Implements `hamstercule/meta_analyst.py` orchestrating: discovery manifest generation (filtering out `>= discovery_before` and `local/`), Meta-Safety Gate (M2), Tier A/B replay (M3), GEPA Pareto archive update (M1), single-use holdout check (M3 + T011), and controlled promotion (`archive_only`, `board_pr` with `approval` + `hot_check`, or `ab_arm`).
  - Exposes `ham meta status | run | archive` subcommands in `hamstercule/cli.py`.
  - `tests/test_meta_loop.py` tests end-to-end synthetic outer-loop cycle (using `fake_agent`), holdout isolation, rejected unsafe patch handling, Pareto archive update, and board-task promotion without touching `ham/main` directly.

---

## 5. Open Calibration Items & What Could Not Be Verified Here

- **Not yet landed on `ham/main`:** Sibling modules **T009** (`novelty.py`), **T010** (`islands.py`), **T011** (`gates.py`), and **T012** (`lineage.py`) are currently in `checking` / `working` states on the board and are not yet merged into this worktree's `hamstercule/` directory. Their interfaces referenced above were verified from `ham task show T009..T012` reports and task specifications, and should be re-checked against merged signatures when implementing M3/M4.
- **Empirical noise calibration (`keep_margin` / `drop_tolerance`):** No live stochastic ML/GPU benchmark run was executed in this research task. For noisy evaluators, `ablation.keep_margin` should be calibrated to the run's empirical rerun standard deviation (e.g., `2 * audit_tolerance` from `local/audit-results.jsonl`) rather than left at `0.0`.
- **Tier B live-model micro-benchmark cost:** `meta.live_eval_budget` defaults to `0` (pure offline Tier A + deterministic `fake_agent` Tier B) because live-model replay cost depends heavily on target repo task duration; operators of `hamstercule-dev` can tune it empirically once M1–M4 land and compare offline replay uplift against live `metrics.ab_block()` results.
