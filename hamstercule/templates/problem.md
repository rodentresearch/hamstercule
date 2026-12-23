# {{name}}

Every agent reads this file first. Keep it complete and exact: agents know nothing else about the problem.

## Goal

What is to be achieved, and what "better" means.

## Metric and evaluator

How a candidate is scored, what a candidate artifact is (a file or directory, and its format), and what makes one
invalid. The command agents use to score an artifact is `ham score <artifact>`.

## Current state

The starting point: the baseline, where it lives, how it was produced.

## Resources

Machines, cores, GPUs, time limits, job queues, data locations, and what share of them an agent may use.

## Rules

Hard constraints. These outrank every other instruction an agent receives.

- Never submit to a leaderboard or push to a remote; the human does that.
- (competition rules, files that must not change, material that is off limits, …)

## Background

Pointers to documents worth reading: reports, notes, papers, prior results.
