# T202: a pinned compute job is not refused right after a hub restart

## What changed
- `hamstercule/compute.py` `Broker.__init__`: keeps `self.started = self.clock()` (the moment the broker, i.e. the hub, started).
- `Broker.submit`: a `--host` job's executor silence is counted from `max(last beat, self.started)`, so an inventory executor not yet heard from since the hub started is accepted (job queued, waits for its beat) and refused only once `host_wait` has passed since start. A host not in the inventory is still refused (`fits`). Message unchanged ("not heard from yet" / "for N minutes"). `host_wait`, `orphans` (T175 running-job rules) and unpinned placement untouched.
- `tests/test_compute_cluster.py`: new `test_a_hub_that_just_started_queues_a_pinned_job_until_the_host_wait_has_passed_since_start` (fresh broker accepts a job pinned to pve2-cpu before any beat, its first beat starts it; unknown host still refused; a fresh broker refuses pve2-gpu once HOST_WAIT+1 has passed since start). The T166 test's "not heard from yet" assertion now advances the clock past the host wait first, since at start that job is accepted by design.

## How it was checked
`ham compute run -- python3 -m unittest tests.test_compute_cluster`: Ran 19 tests, OK. Without the change the new test's first submit (at start + HOST_WAIT - 1, no beat) would raise HostDown.

## Anchors
DID count a pinned host's silence from the later of its last beat and Broker.started
WHERE hamstercule/compute.py:608 Broker.__init__
WHERE hamstercule/compute.py:640-643 Broker.submit
WHERE tests/test_compute_cluster.py:638 test_a_hub_that_just_started_queues_a_pinned_job_until_the_host_wait_has_passed_since_start
VERIFY ham compute run -- python3 -m unittest tests.test_compute_cluster
