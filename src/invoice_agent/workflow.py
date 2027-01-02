"""One case as a workflow: propose, save, wait for a person, check the decision, post.

The tables of the cases decide what is true, and the graph only orders the steps. So a thread
that is missing or too old is no loss: another one takes its place at the waiting step.
"""

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Literal

import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, StateSnapshot, interrupt
from mcp import Client

from invoice_agent.actions import build_action_server
from invoice_agent.cases import CaseError, CaseStore, DatabaseProblem, DecisionAction, Status
from invoice_agent.checkpoints import clear_checkpoints, one_at_a_time, open_checkpoints
from invoice_agent.database import explain
from invoice_agent.langfuse_client import OBSERVATION_TYPE, case_attributes
from invoice_agent.result import Result
from invoice_agent.run import CaseFiles, ProposalState, case_span, proposal_graph, record_result
from invoice_agent.tracing import open_span

# Raise it when the steps or the state change. Threads of another version are not continued.
GRAPH_VERSION = 1

_log = logging.getLogger(__name__)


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
            state = _read(graph, config)
            start = None
            same = state is not None and state.values.get("fingerprint") == fingerprint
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
        with self._graph() as graph, _alone(graph, config):
            state = _read(graph, config)
            if state is None or state.next != ("save",):
                return
            saved = self.load(case_id)
            files = CaseFiles(saved.proposal.records, saved.pdf)
            current = state.values.get("version") == GRAPH_VERSION
            if not current or self._saved_number(state.values, files) is None:
                # Another version wrote it, or another program saved its own proposal first.
                _forget(graph, config)
            else:
                graph.invoke(None, config, context=files, durability="sync")

    def approve(self, case_id: str, proposal_id: int, reviewer: str) -> Status:
        """Save the decision, then post through the workflow. The same for the two below.

        The new status is "approved" if the posting did not work. `resume` makes up for it.
        """
        return self._decide_and_continue(case_id, proposal_id, reviewer, "approved")

    def edit(
        self, case_id: str, proposal_id: int, reviewer: str, amount: int, reason: str
    ) -> Status:
        return self._decide_and_continue(case_id, proposal_id, reviewer, "edited", amount, reason)

    def reject(self, case_id: str, proposal_id: int, reviewer: str, reason: str) -> Status:
        return self._decide_and_continue(case_id, proposal_id, reviewer, "rejected", reason=reason)

    def resume(self) -> list[tuple[str, Status]]:
        """Finish every decided case that stopped on the way. Return those, with their status."""
        decided = [s for s in self.summaries() if s.status not in ("waiting", "outdated")]
        with self._graph() as graph:
            stopped = [
                summary
                for summary in decided
                if summary.status == "approved" or self._is_unfinished(graph, summary.case_id)
            ]
        return [
            (summary.case_id, self._continue(summary.case_id, summary.proposal_id, summary.status))
            for summary in stopped
        ]

    def clear(self) -> int:
        # The checkpoints first: a case without its thread can go on, so a stop here is no loss.
        try:
            clear_checkpoints(self._url)
        except psycopg.Error as error:
            raise DatabaseProblem(explain(error)) from error
        return super().clear()

    def _decide_and_continue(
        self,
        case_id: str,
        proposal_id: int,
        reviewer: str,
        action: DecisionAction,
        amount: int | None = None,
        reason: str = "",
    ) -> Status:
        status = self.decide(case_id, proposal_id, reviewer, action, amount, reason)
        return self._continue(case_id, proposal_id, status)

    def _continue(self, case_id: str, proposal_id: int, status: Status) -> Status:
        """Move the thread of a decided case, and return the status after it.

        The decision is saved by now. An error would make the person decide again, so there is
        none, and the status says how far the case got.
        """
        try:
            self._move(case_id, proposal_id)
        except Exception as error:
            # The cause, because a `DatabaseProblem` says to run the same command again.
            cause = error.__cause__ or error
            _log.warning(
                "The decision on %s is saved, but its workflow stopped. %s: %s\n"
                "Run `invoice-agent resume`.",
                case_id,
                type(cause).__name__,
                cause,
            )
        if status != "approved":
            return status
        try:
            return self.load(case_id).status
        except CaseError:
            return status

    def _move(self, case_id: str, proposal_id: int) -> None:
        config = _thread(case_id, self.count_proposals(case_id))
        with self._graph() as graph, _alone(graph, config):
            state = _read(graph, config)
            usable = (
                state is not None
                and state.values.get("version") == GRAPH_VERSION
                and state.values.get("proposal_id") == proposal_id
            )
            saved = self.load(case_id)
            if usable and not state.next and saved.status != "approved":
                return  # Another program was faster.
            # An old thread can stand at `post` although this case was never approved.
            steps = [("check_decision",)]
            if saved.status in ("approved", "posted"):
                steps.append(("post",))
            if usable and state.next in steps:
                graph.invoke(None, config, durability="sync")
                return
            if not usable or state.next != ("wait",):
                _forget(graph, config)
                start = {
                    "case_id": case_id,
                    "method": saved.proposal.method,
                    "model": saved.proposal.model,
                    "version": GRAPH_VERSION,
                    "proposal_id": proposal_id,
                }
                graph.invoke(start, config, durability="sync")
            graph.invoke(Command(resume=proposal_id), config, durability="sync")

    def _is_unfinished(self, graph: CompiledStateGraph, case_id: str) -> bool:
        state = _read(graph, _thread(case_id, self.count_proposals(case_id)))
        return state is not None and bool(state.next)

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

        async def post_payment() -> str:
            async with Client(build_action_server(self)) as client:
                result = await client.call_tool("post_payment", arguments)
            text = " ".join(part.text for part in result.content)
            if result.is_error:
                raise CaseError(text)
            return text

        with open_span("post_payment") as span:
            span.set_attributes(case_attributes(state["case_id"], state["method"]))
            span.set_attributes(
                {
                    OBSERVATION_TYPE: "tool",
                    "openinference.span.kind": "TOOL",
                    "input.value": json.dumps(arguments),
                    "input.mime_type": "application/json",
                }
            )
            span.set_attribute("output.value", asyncio.run(post_payment()))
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


def _alone(graph: CompiledStateGraph, config: RunnableConfig) -> AbstractContextManager[None]:
    return one_at_a_time(graph.checkpointer.conn, config["configurable"]["thread_id"])


def _read(graph: CompiledStateGraph, config: RunnableConfig) -> StateSnapshot | None:
    """None if the thread is there but another version wrote something that this one cannot read."""
    try:
        # With the steps inside `propose`, which have checkpoints of their own.
        return graph.get_state(config, subgraphs=True)
    except psycopg.Error:
        raise
    except Exception:
        return None


def _forget(graph: CompiledStateGraph, config: RunnableConfig) -> None:
    graph.checkpointer.delete_thread(config["configurable"]["thread_id"])


def _fingerprint(files: CaseFiles, method: str, model_name: str) -> str:
    """Of everything that the steps before the waiting one depend on."""
    parts = (files.records.model_dump_json(), method, model_name, str(GRAPH_VERSION))
    digest = hashlib.sha256(files.pdf)
    for part in parts:
        digest.update(hashlib.sha256(part.encode()).digest())
    return digest.hexdigest()
