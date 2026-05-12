from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from langgraph.graph import END, START, StateGraph

from orchestration.nodes import AgentRuntime
from orchestration.state import AgentState, build_initial_state


def _route_entry(state: AgentState) -> str:
    next_node = state.get("next_node", "synthesizer")
    return next_node if next_node != "end" else END


def _route_worker(state: AgentState) -> str:
    next_node = state.get("next_node", "synthesizer")
    return next_node if next_node != "end" else END


@lru_cache(maxsize=1)
def get_runtime() -> AgentRuntime:
    return AgentRuntime(Path(__file__).resolve().parents[1])


@lru_cache(maxsize=1)
def get_agent_graph():
    runtime = get_runtime()
    graph = StateGraph(AgentState)
    graph.add_node("entry", runtime.entry_node)
    graph.add_node("general_chat", runtime.general_chat_node)
    graph.add_node("task_executor", runtime.task_executor_node)
    graph.add_node("download_worker", runtime.download_worker_node)
    graph.add_node("synthesizer", runtime.synthesizer_node)

    graph.add_edge(START, "entry")
    graph.add_conditional_edges(
        "entry",
        _route_entry,
        {
            "general_chat": "general_chat",
            "task_executor": "task_executor",
            "download_worker": "download_worker",
            "synthesizer": "synthesizer",
            END: END,
        },
    )
    graph.add_edge("general_chat", END)
    graph.add_conditional_edges(
        "task_executor",
        _route_worker,
        {
            "synthesizer": "synthesizer",
            END: END,
        },
    )
    graph.add_conditional_edges(
        "download_worker",
        _route_worker,
        {
            "synthesizer": "synthesizer",
            END: END,
        },
    )
    graph.add_edge("synthesizer", END)
    return graph.compile()


def run_agent_query(query: str, *, max_iterations: int = 8):
    graph = get_agent_graph()
    state = build_initial_state(query, max_iterations=max_iterations)
    return graph.invoke(state)
