set -x
python3 tests/run.py -j 4 test_census; echo "census exit $?"
for i in 1 2 3; do python3 -m unittest tests.test_board.StandingAgent.test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works 2>&1 | tail -3; done
python3 -m unittest tests.test_board.StandingAgent 2>&1 | tail -3
