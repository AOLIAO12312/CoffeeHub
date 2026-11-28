import pytest

from coffeehub import agent


@pytest.fixture
def approved_leave():
    def submit_and_approve(text, employee_id):
        case = agent.start_leave_event(text, employee_id)
        return agent.decide_leave(case["case_id"], "approve")

    return submit_and_approve
