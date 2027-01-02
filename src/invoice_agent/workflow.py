"""One case as a workflow: propose, save, wait for a person, check the decision, post.

The tables of the cases decide what is true, and the graph only orders the steps. So a thread
that is missing or too old is no loss: another one takes its place at the waiting step.
"""

import asyncio
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from mcp import Client

from invoice_agent.actions import build_action_server
from invoice_agent.cases import CaseError, CaseStore, DatabaseProblem
from invoice_agent.checkpoints import open_checkpoints
from invoice_agent.database import explain
from invoice_agent.result import Result
from invoice_agent.run import CaseFiles, ProposalState, case_span, proposal_graph, record_result

# Raise it when the steps or the state change. Threads of another version are not continued.
GRAPH_VERSION = 1


class WorkflowState(ProposalState, total=False):
    method: str
    model: str
    fingerprint: str
    version: int
    proposal_id: int


class CaseWorkflow(CaseStore):
    """Saved cases that wait in a workflow between the proposal and the posting."""

    def propose(self, case_id: str, files: CaseFiles, method: str, model_name: str) -> Result:
        """Process a case and save its proposal. A case that stopped continues where it was."""
        fingerprint = _fingerprint(files, method, model_name)
        config = _thread(case_id, self.count_proposals(case_id) + 1)
        with self._graph() as graph, case_span(case_id, method) as span:
            state = graph.get_state(config)
            start = None
            same = state.values.get("fingerprint") == fingerprint
            if not same or state.next not in (("propose",), ("save",)):
                _forget(graph, config)
                start = {
                    "case_id": case_id,
                    "method": method,
                    "model": model_name,
                    "fingerprint": fingerprint,
                    "version": GRAPH_VERSION,
                }
            values = graph.invoke(start, config, context=files, durability="sync")
            result = Result.model_validate_json(values["result"])
            record_result(span, result)
            return result

    def catch_up(self, case_id: str) -> None:
        """Bring a saved case to the waiting step, if it stopped right after it was saved."""
        config = _thread(case_id, self.count_proposals(case_id))
        with self._graph() as graph:
            state = graph.get_state(config)
            if state.next != ("save",):
                return
            saved = self.load(case_id)
            files = CaseFiles(saved.proposal.records, saved.pdf)
            if self._saved_number(state.values, files) is None:
                # Another program saved its own proposal first.
                _forget(graph, config)
            else:
                graph.invoke(None, config, context=files, durability="sync")

    @contextmanager
    def _graph(self) -> Iterator[CompiledStateGraph]:
        graph = StateGraph(WorkflowState, context_schema=CaseFiles)
        graph.add_node("propose", proposal_graph())
        graph.add_node("save", self._save)
        graph.add_node("wait", _wait)
        graph.add_node("check_decision", self._check_decision)
        graph.add_node("post", self._post)
        graph.add_conditional_edges(START, _first_step, ["propose", "wait"])
        graph.add_edge("propose", "save")
        graph.add_edge("save", "wait")
        graph.add_edge("wait", "check_decision")
        graph.add_edge("post", END)
        try:
            with open_checkpoints(self._url) as saver:
                yield graph.compile(checkpointer=saver)
        except psycopg.Error as error:
            raise DatabaseProblem(explain(error)) from error

    def _save(self, state: WorkflowState, runtime: Runtime[CaseFiles]) -> WorkflowState:
        files = runtime.context
        number = self._saved_number(state, files)
        if number is None:
            result = Result.model_validate_json(state["result"])
            number = self.save_proposal(
                files.records, files.pdf, result, state["method"], state["model"]
            )
        return {"proposal_id": number}

    def _saved_number(self, state: WorkflowState, files: CaseFiles) -> int | None:
        """The number of this proposal, if the program stopped after it saved it."""
        saved = self.find(state["case_id"])
        if saved is None or saved.needs_processing:
            return None
        latest = saved.proposal
        result = Result.model_validate_json(state["result"])
        mine = (files.records, result, state["method"], state["model"])
        same = (latest.records, latest.result, latest.method, latest.model) == mine
        return latest.proposal_id if same else None

    def _check_decision(self, state: WorkflowState) -> Command[Literal["post", "wait", "__end__"]]:
        """Whoever continued the thread, only a saved decision leads to the posting."""
        status = self.load(state["case_id"]).status
        return Command(goto={"approved": "post", "waiting": "wait"}.get(status, END))

    def _post(self, state: WorkflowState) -> WorkflowState:
        arguments = {"case_id": state["case_id"], "proposal_id": state["proposal_id"]}

        async def post_payment() -> None:
            async with Client(build_action_server(self)) as client:
                result = await client.call_tool("post_payment", arguments)
            if result.is_error:
                raise CaseError(" ".join(part.text for part in result.content))

        asyncio.run(post_payment())
        return {}


def _first_step(state: WorkflowState) -> str:
    return "wait" if "proposal_id" in state else "propose"


def _wait(state: WorkflowState) -> WorkflowState:
    # Nothing else belongs here, because this step runs again when the thread continues.
    interrupt(state["proposal_id"])
    return {}


def _thread(case_id: str, number: int) -> RunnableConfig:
    """A case has one thread for each of its proposals."""
    return {"configurable": {"thread_id": f"{case_id}/{number}"}}


def _forget(graph: CompiledStateGraph, config: RunnableConfig) -> None:
    graph.checkpointer.delete_thread(config["configurable"]["thread_id"])


def _fingerprint(files: CaseFiles, method: str, model_name: str) -> str:
    """Of everything that the steps before the waiting one depend on."""
    parts = (files.records.model_dump_json(), method, model_name, str(GRAPH_VERSION))
    digest = hashlib.sha256(files.pdf)
    for part in parts:
        digest.update(hashlib.sha256(part.encode()).digest())
    return digest.hexdigest()
