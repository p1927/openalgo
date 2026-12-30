"""The real sandbox engine and square-off scheduler a test starts end with that test.

The two tests run in file order: the first leaves them running, as a paper-bot save does.
"""

from sandbox import execution_thread, squareoff_thread
from services.agent import bots


def test_a_test_starts_the_sandbox() -> None:
    bots.run_the_sandbox()

    assert execution_thread.is_execution_engine_running()
    assert squareoff_thread.is_squareoff_scheduler_running()


def test_the_next_test_finds_it_stopped() -> None:
    assert not execution_thread.is_execution_engine_running()
    assert not squareoff_thread.is_squareoff_scheduler_running()
