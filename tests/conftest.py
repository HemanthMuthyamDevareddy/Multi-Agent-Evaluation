import time

import pytest

from essay_agent.graph.run_graph import reset_default_graph

_RAN_INTEGRATION_TEST = False


@pytest.fixture(autouse=True)
def _integration_rate_limit_spacing(request):
    """Space live API integration tests to respect Gemini Free Tier per-minute limits."""
    global _RAN_INTEGRATION_TEST
    if request.node.get_closest_marker("integration"):
        if _RAN_INTEGRATION_TEST:
            time.sleep(25)
        _RAN_INTEGRATION_TEST = True
        reset_default_graph()
