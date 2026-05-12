"""LangGraph orchestration package."""

__all__ = ["get_agent_graph", "get_runtime", "run_agent_query"]


def get_agent_graph():
    from orchestration.graph import get_agent_graph as _get_agent_graph

    return _get_agent_graph()


def get_runtime():
    from orchestration.graph import get_runtime as _get_runtime

    return _get_runtime()


def run_agent_query(query: str, max_iterations: int = 8):
    from orchestration.graph import run_agent_query as _run_agent_query

    return _run_agent_query(query, max_iterations=max_iterations)
