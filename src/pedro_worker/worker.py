"""The slow loop: utterance → proposal → validate → identity → Kei → execute → record.

Every step that is not an explicit success ends in a refusal, and every
utterance ends in exactly one audit entry and one ``AgentResult`` -- except an
unconfirmed ``delegate_task`` (Step 14, protocol v3), which ends in two of each:
``started`` at once, then the run's final result when the agent finishes.

``delegate_task`` does not ask Kei: the worker only hands the request on, and the
Pi agents are the governed side (kei-lime-pi and their tools' Kei connector
calls). The worker still validates it deterministically: closed catalog, agent
in the registry, request limits, the in-flight cap.

With ``assistant`` in the config none of that runs. Every request goes to the one
assistant in its sandbox, word for word (``pedro_worker.assistant``). Its answer is
spoken; a change it proposes is validated, authorized and held exactly like a model's.

With ``assistant`` and ``routing.send_or_drop`` the model sorts and works as without an
assistant, but has ``ask_assistant`` in place of its own mail tool. That ends the loop: the
assistant gets the owner's words, and the model never sees its answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from haikeilabs.agentware.kei import tool_args_digest
from haikeilabs.agentware.middleware import PolicyEvaluator
from pydantic import ValidationError

from pedro_agents.contract import AssistantResult, Draft
from pedro_protocol import (
    MAX_LINE_BYTES,
    MAX_RESULT_TEXT_BYTES,
    AgentResult,
    DecodeError,
    Notification,
    NotificationKind,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    UserUtterance,
    WorkerEvent,
    decode_line,
    encode_line,
)
from pedro_protocol.ipc import LineWriter, OwnerSocket, check_owner_socket, offer

from . import drafts
from .answers import (
    CHAT_NOTE,
    CLOCK_NOTE,
    MAIL_NOTE,
    WEB_NOTE,
    Kind,
    Talk,
    said_aloud,
    together,
    web_task,
)
from .assistant import TEXT_UNAVAILABLE, Assistant, AssistantDriver, AssistantFailed
from .audit import AuditEntry, AuditLog, event_entry, pseudonym
from .catalog import (
    CREATE_OPERATIONS,
    DELEGATE_TASK,
    READ_EMAIL,
    WRITE_OPERATIONS,
    Capabilities,
    DelegateTaskArgs,
    Proposal,
    ProposalError,
    parse_tool_call_list,
    tool_definitions,
    validate_arguments,
)
from .config import Identity, WorkerConfig
from .decider import Decider
from .delegate import (
    TEXT_NOT_CONFIGURED,
    TEXT_STARTED,
    AgentRuns,
    Delegation,
    DelegationFailed,
    RunFinished,
)
from .guardrails import STEP_HANDOFF_CHECKED, ModelGuard, step_enforcer
from .handlers import FixtureHandlers, cap_spoken, cut_marked, describe, offer_text
from .mail import build_mailbox
from .model import ChoosingModel, FollowUpModel, ModelError, ProposalModel
from .policy import authorize
from .ratelimit import MAX_ACTIVE_ITEMS, RateLimiter
from .reasoning import (
    ReasoningError,
    ReasoningSummary,
    UnbalancedThinkingError,
    examine,
    reasoning_text,
)
from .scheduler import NotificationSink, Scheduler
from .send_or_drop import (
    ASK_ASSISTANT,
    ASK_WEB,
    CANNOT_DO,
    FIRST,
    RETRY,
    Choice,
    parse_reply,
    written_call,
)
from .speech import spoken_answer as spoken_answer  # also used by the evals
from .speech import without_links
from .store import Notice, Store, local_now
from .transcript import PRUNE_EVERY, TranscriptLog, prune_pi_logs, prune_transcript

logger = logging.getLogger(__name__)

FRAMEWORK = "pedro-worker"

# Spoken texts are fixed strings: no model output and no Kei detail is ever spoken.
TEXT_NO_IDENTITY = "I can't act on that, because I haven't been set up with an owner yet."
TEXT_MODEL_DOWN = "I couldn't get an answer, so I did nothing."
TEXT_INVALID = "I couldn't turn that into a safe request, so I did nothing."
TEXT_DENIED = "I'm not allowed to do that, so I did nothing."
TEXT_LINK = "Kei needs you to link or reconnect your account before I can do that."
TEXT_FAILED = "That didn't work, and nothing was changed."
TEXT_CANNOT = "I can't do that, so I did nothing."
TEXT_UNCLEAR = "I'm not sure what to look up. Please ask me the whole question."
TEXT_QUESTION = "I haven't done that yet. {question}"
TEXT_RATE_LIMITED = "That's too many requests too quickly, so I did nothing. Try again in a bit."
TEXT_OUT_OF_STEPS = "I ran out of steps for that."
TEXT_HANDOFF_AFTER_RESULT = (
    "I didn't pass that to an agent, because it came after reading your data. Ask me directly."
)
# A phrase with two requests, of which only the email went to the assistant:
TEXT_ONLY_EMAIL = "That's only the email part. Please ask me for the rest again."
TEXT_ONE_AT_A_TIME = (
    "That was more than one thing, and I've done none of it. Please ask me for one at a time."
)
TEXT_NOTHING_YET = "I haven't done anything about this one, so please ask me again."
MAX_READ_BACK_CHARS = 300
"""About 20 seconds of speech. The owner approves what they heard, so a hand-off is
read back whole or not offered at all."""
TEXT_TOO_LONG = "That's too long to read back, so I didn't send it. Ask me in fewer words."
TEXT_OUT_OF_TIME = "I ran out of time for that."
MODEL_WROTE = frozenset({"answer", "final_answer", "direct_answer", "question", "draft_saved"})
"""The reasons of an answer that the model or the assistant wrote."""
TEXT_NO_ANSWER = "Sorry, I lost my train of thought. Could you ask me again?"
TEXT_DRAFT_TOO_LONG = "That draft came out too long for {platform}, so I didn't save it."
TEXT_DRAFT_NOT_SAVED = "I wrote a draft, but I couldn't save it."
LATE_AFTER_S = 600
"""A notice taken later than this says when it was due."""


@dataclass
class WorkerCounters:
    connects: int = 0
    utterances_received: int = 0
    lines_rejected: int = 0
    utterances_dropped_queue_full: int = 0
    executed: int = 0
    denied: int = 0
    invalid_proposal: int = 0
    no_action: int = 0
    failed: int = 0
    needs_confirmation: int = 0
    started: int = 0
    fires: int = 0


class Worker:
    def __init__(
        self,
        config: WorkerConfig,
        model: ProposalModel,
        evaluator: PolicyEvaluator,
        handlers: FixtureHandlers | None = None,
        audit: AuditLog | None = None,
        store: Store | None = None,
        sink: NotificationSink | None = None,
        on_reasoning: Callable[[ReasoningSummary], None] | None = None,
        limiter: RateLimiter | None = None,
        agents: tuple[str, ...] = (),
        delegation: Delegation | None = None,
        capabilities: Capabilities | None = None,
        driver: AssistantDriver | None = None,
        pi_logs: Path | None = None,
    ) -> None:
        """``driver`` runs the assistant and is needed exactly when the config has one.
        ``pi_logs`` is where the assistant's own logs are copied to."""
        self.config = config
        self.agents = agents if agents or delegation is None else delegation.agents
        """Registry agent names loaded at start: the ``delegate_task`` enum (empty: no tool)."""
        self.direct_agents: frozenset[str] = frozenset()
        """Agents with ``confirm: false``: their ``delegate_task`` runs at once."""
        self.runs: AgentRuns | None = None
        if capabilities is None:
            capabilities = {} if delegation is None else delegation.capabilities
        self.capabilities: dict[str, tuple[str, ...]] = {
            name: tuple(capabilities.get(name, ())) for name in self.agents
        }
        """Each agent's ``capabilities``: the ``delegate_task`` actions it accepts (the
        schema enum and the validation context)."""
        if delegation is not None and delegation.backend is not None:
            self.direct_agents = delegation.unconfirmed
            self.runs = AgentRuns(delegation.backend)
        self.guard: ModelGuard | None = None
        if config.routing.guardrails:
            names = [t["function"]["name"] for t in tool_definitions(self.agents)]
            if config.email_to_assistant:
                names = [ASK_ASSISTANT, *(n for n in names if n != READ_EMAIL)]
            self.guard = ModelGuard(
                names,
                max_errors=config.routing.max_model_errors,
                window_minutes=config.routing.error_window_minutes,
            )
        self.transcript = (
            None if config.conversation_log is None else TranscriptLog(config.conversation_log)
        )
        self.assistant: Assistant | None = None
        if config.assistant is not None:
            if driver is None:
                raise ValueError("an assistant is configured, but there is no driver")
            self.assistant = Assistant(config.assistant, driver, self.transcript)
            self.requests = RateLimiter(calls_per_hour=config.assistant.requests_per_hour)
        self._pi_logs = pi_logs
        self._answers: set[asyncio.Task[None]] = set()
        self._handed_over = asyncio.Event()
        """The phrase that is being handled is the assistant's now, so the next one can start."""
        self._sending = asyncio.Lock()
        self.steps = step_enforcer()
        """Agentware ``StepEnforcer``: ``delegate_task`` needs its hand-off check first."""
        self.outbox: asyncio.Queue[AgentResult | RequestTaken | RequestHandedOver] = asyncio.Queue()
        """Every result for the result socket, in order: answers, then finished runs."""
        self.talk = Talk()
        self.decider = Decider(config.routing.decision_s, config.routing.decision_down_s)
        if config.routing.send_or_drop and not isinstance(model, ChoosingModel):
            raise ValueError("routing.send_or_drop needs a model that can choose")
        self.model = model
        self.evaluator = evaluator
        self.store = store if store is not None else Store.open(config.state_db)
        self.handlers = (
            handlers
            if handlers is not None
            else FixtureHandlers(
                store=self.store,
                calendar_path=config.calendar_ics,
                mailbox=build_mailbox(config.mail),
                delegator=None if delegation is None else delegation.delegator,
            )
        )
        self.now: Callable[[], datetime] = local_now
        """Wall-clock time, local and aware: pending expiry and reminder times use it."""
        self.audit = audit if audit is not None else AuditLog(config.audit_log)
        self.counters = WorkerCounters()
        self.on_reasoning = on_reasoning
        """``--debug-reasoning``: sees Agentware's bounded summaries, never the raw text."""
        self.limiter = limiter if limiter is not None else RateLimiter()
        self.scheduler = Scheduler(
            self.store,
            evaluator,
            self.handlers,
            config.identity,
            sink,
            self.audit,
            now=lambda: self.now(),
            assistant=self.assistant,
            only_email=config.email_to_assistant,
        )

    async def handle(self, utterance: UserUtterance) -> AgentResult:
        """Decide and act on one utterance. Never raises for a refusal."""
        correlation_id = uuid.uuid4().hex[:16]
        identity = self.config.identity
        record = _Recorder(self, utterance, correlation_id, identity)

        # 1. Identity comes from runtime config. Without it, stop before the model.
        if identity is None:
            return record.done(Outcome.DENIED, TEXT_NO_IDENTITY, reason="missing_identity")
        if self.transcript is not None:
            self.transcript.record(correlation_id, "utterance", **_owner_said(utterance))
        if self.assistant is not None and not self.config.email_to_assistant:
            return await self._hand_over(self.assistant, utterance, record)

        # 2. The tool loop (Step 14; it replaces the Step 04 one-call rule): at most
        #    ``max_steps`` model steps in ``reply_budget_s``. Every model reply is
        #    untrusted data; every call in it is validated, checked and authorized on
        #    its own, in order. Reads run straight through and their results go back to
        #    the model; a write pauses the loop with its read-back; a hand-off ends it.
        routing = self.config.routing
        deadline = time.monotonic() + routing.reply_budget_s
        history: list[dict[str, Any]] = []
        done: list[str] = []
        record.model_ms = 0
        # With ``send_or_drop``, what is not a job ends here, and everything after this
        # line is answered aloud. ``retried``: the model got its one second chance.
        sent = routing.send_or_drop
        if sent and (ended := await self._not_a_job(record, utterance, deadline)) is not None:
            return ended
        retried = insist = False
        to_pi = (ASK_ASSISTANT,) if self.config.email_to_assistant else ()
        for step in range(1, routing.max_steps + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._ran_out(record, TEXT_OUT_OF_TIME, "out_of_time", done)
            if step > 1 and not isinstance(self.model, FollowUpModel):
                break  # a one-step model: answer with what this step did
            t0 = time.monotonic()
            try:
                async with asyncio.timeout(remaining):
                    if sent:
                        assert isinstance(self.model, ChoosingModel)
                        if insist:
                            message = await self.model.insist(utterance.text)
                        else:
                            message = await self.model.work(utterance.text, history)
                    elif step == 1:
                        message = await self.model.propose(utterance.text)
                    else:
                        assert isinstance(self.model, FollowUpModel)
                        message = await self.model.follow_up(utterance.text, history)
            except TimeoutError:
                record.model_ms += _ms(t0)
                return self._ran_out(record, TEXT_OUT_OF_TIME, "out_of_time", done)
            except ModelError as exc:
                record.model_ms += _ms(t0)
                logger.warning("no model reply at step %d (%s)", step, exc)
                # Moshi mode does not speak ``TEXT_MODEL_DOWN``: it may have been chat.
                text = TEXT_FAILED if sent else TEXT_MODEL_DOWN
                return record.done(Outcome.FAILED, text, reason="model_unavailable")
            record.model_ms += _ms(t0)
            insisted, insist = insist, False
            can_retry = sent and not retried and step < routing.max_steps

            # 3. Reasoning: validated by Agentware's adapter; the audit keeps only a length
            #    and a digest, the dev transcript keeps the text. Never spoken.
            try:
                reasoning = examine(message, self.config.model.model)
            except UnbalancedThinkingError:
                if message.get("tool_calls"):
                    return record.done(
                        Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason="malformed_reasoning"
                    )
                if sent and not done:
                    if can_retry:
                        retried = insist = True
                        continue
                    return record.done(Outcome.FAILED, TEXT_FAILED, reason="malformed_reasoning")
                # Text only: none of it is safe to speak. The reads that ran are the
                # answer; with none, the voice says its fallback phrase.
                return self._final_answer(record, {}, done, "malformed_reasoning")
            except ReasoningError:
                return record.done(
                    Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason="malformed_reasoning"
                )
            record.reasoning_chars = (record.reasoning_chars or 0) + reasoning.chars
            record.reasoning_digest = reasoning.digest or record.reasoning_digest
            if self.on_reasoning is not None and not reasoning.tree.empty():
                self.on_reasoning(reasoning)
            if self.transcript is not None:
                self.transcript.record(
                    correlation_id, "model", step=step, reasoning=reasoning_text(message),
                    content=message.get("content"), tool_calls=message.get("tool_calls"),
                    finish_reason=message.get("finish_reason"),
                    completion_tokens=message.get("completion_tokens"),
                )  # fmt: skip

            if insisted and not message.get("tool_calls"):
                written = written_call(message.get("content"), utterance.text)
                message = {**message, "tool_calls": written}
            if sent:
                try:
                    replies = (*to_pi, *(RETRY if insisted else FIRST))
                    reply = parse_reply(message.get("tool_calls"), replies)
                except ProposalError as exc:
                    return record.done(Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason=exc.reason)
                if reply is not None:
                    return await self._replied(record, utterance, *reply, done=done)

            # 3b. Agentware guardrails correct the model; they never allow anything.
            if self.guard is not None:
                verdict = self.guard.check(message, utterance.session_id, utterance.text)
                message = verdict.message
                can_ask_again = isinstance(self.model, FollowUpModel)
                if sent:
                    can_ask_again = can_retry
                if verdict.nudge is not None and can_ask_again and step < routing.max_steps:
                    retried = True
                    history += [
                        {"role": "assistant", "content": _text(message)},
                        {"role": verdict.nudge.role, "content": verdict.nudge.content},
                    ]
                    continue

            # 4. Validate every call against the closed catalog. Kei is not asked about
            #    an invalid turn, and nothing in it runs.
            try:
                # The guard may have made a call of text, after the check for replies above.
                if reply := parse_reply(message.get("tool_calls"), to_pi):
                    return await self._replied(record, utterance, *reply, done=done)
                calls = parse_tool_call_list(
                    message.get("tool_calls"), self.agents, self.capabilities
                )
                if to_pi and any(p.operation == READ_EMAIL for _, p in calls):
                    raise ProposalError("unknown_operation")  # it was not offered
            except ProposalError as exc:
                return record.done(Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason=exc.reason)
            proposal = None if not calls else calls[0][1]
            if proposal is None and sent and not done:
                # Nothing ran, so the reply is not spoken: it may claim that something did.
                if can_retry:
                    retried = insist = True
                    continue
                return record.done(Outcome.FAILED, TEXT_FAILED, reason="no_tool_call")
            if proposal is None and step == 1:
                # The direct-answer branch: the model's own text, made safe to speak.
                answer = spoken_answer(_text(message))
                if answer:
                    return record.done(Outcome.NO_ACTION, answer, reason="direct_answer")
                return record.done(Outcome.NO_ACTION, "", reason="no_tool_call")
            if proposal is None:
                return self._final_answer(record, message, done)

            history.append(_assistant_turn(calls))
            for index, (call_id, proposal) in enumerate(calls):
                after_result = any(m.get("role") == "tool" for m in history)
                ran = await self._run_call(record, utterance, proposal, step, index, after_result)
                if isinstance(ran, AgentResult):
                    return ran
                done.append(ran)
                history.append(_tool_result(call_id, proposal.operation, ran))
                if self.transcript is not None:
                    self.transcript.record(
                        correlation_id, "tool_result", step=step, operation=proposal.operation,
                        result=ran,
                    )  # fmt: skip
        else:
            return self._ran_out(record, TEXT_OUT_OF_STEPS, "out_of_steps", done)
        # A one-step model after reads: the worker-written read results are the answer.
        return record.done(Outcome.EXECUTED, " ".join(done), decision="allow", reason="allow")

    async def _not_a_job(
        self, record: _Recorder, utterance: UserUtterance, deadline: float
    ) -> AgentResult | None:
        """``None``: a job, so the tool loop goes on. Without a clear choice nothing runs."""
        assert isinstance(self.model, ChoosingModel)
        t0 = time.monotonic()
        session, seq, now = utterance.session_id, utterance.seq, self.now()
        last = self.talk.last(session, now, utterance.unheard)
        choice = await self.decider.choose(self.model, utterance.text, last, deadline - t0)
        record.model_ms = _ms(t0)
        if self.transcript is not None:
            self.transcript.record(
                record.correlation_id, "send_or_drop", choice=choice or "FAILED",
                ms=record.model_ms,
            )  # fmt: skip
        if choice is None:
            return record.done(Outcome.FAILED, TEXT_MODEL_DOWN, reason="model_unavailable")
        if choice is Choice.DROP:
            return record.done(Outcome.NO_ACTION, "", reason="dropped")
        # Now, not with the answer: Moshi heard it too and is about to speak.
        own_words = choice in (Choice.ANSWER, Choice.CHAT)
        # The owner went on before an answer came. Then this one is for all of it. The reply to a
        # job cannot answer a question too, so there that answer is still said first.
        waiting = self.talk.waiting(session, now, utterance.unheard)
        covers = [w for w in waiting if own_words or w.kind is Kind.CHAT]
        self.talk.forget([w.seq for w in covers])
        replaces = tuple(w.seq for w in covers)
        self.outbox.put_nowait(RequestTaken(session, seq, own_words=own_words, replaces=replaces))
        if choice in (Choice.WEB, Choice.MORE):
            return await self._look_up(record, utterance, goes_on=choice is Choice.MORE)
        if not own_words:
            self.talk.begin(session, seq, Kind.JOB, utterance.text, now)
            return None
        chat = choice is Choice.CHAT and all(w.kind is Kind.CHAT for w in covers)
        asked = together([*(w.owner for w in covers), utterance.text])
        kind = Kind.CHAT if chat else Kind.QUESTION
        self.talk.begin(session, seq, kind, asked, now)
        return await self._answer_it(record, utterance, asked, deadline, chat=chat)

    async def _look_up(
        self, record: _Recorder, utterance: UserUtterance, *, goes_on: bool
    ) -> AgentResult:
        """The assistant searches the web. It gets the owner's words from here and from the web
        questions before it, and nothing else of theirs (``Assistant.web_request``)."""
        assert self.assistant is not None
        session, seq, now = utterance.session_id, utterance.seq, self.now()
        # Also in the result: a failure of the assistant is not a failure of the model.
        record.operation = ASK_WEB
        before = self.talk.web_before(session, now) if goes_on else ()
        if goes_on and not before:
            self.talk.begin(session, seq, Kind.JOB, utterance.text, now)
            # Not ``no_action``: Moshi mode leaves that text unsaid.
            return record.done(Outcome.EXECUTED, TEXT_UNCLEAR, reason="unclear")
        self.talk.begin(session, seq, Kind.WEB, utterance.text, now, before)
        self._handed_over.set()
        began = RequestHandedOver(session, seq, web=True)
        result = await self._hand_over(
            self.assistant, utterance, record,
            on_started=lambda: self.outbox.put_nowait(began),
            web=web_task(before, utterance.text),
        )  # fmt: skip
        self.talk.job_done(session, seq)
        return result

    async def _answer_it(
        self,
        record: _Recorder,
        utterance: UserUtterance,
        asked: str,
        deadline: float,
        *,
        chat: bool,
    ) -> AgentResult:
        """The model's own words, from a call without tools: nothing is read or changed, and
        a tool call in the reply is ignored. ``asked``: this phrase, and those before it that had
        no answer yet."""
        one_voice = self.config.routing.one_voice
        notes = [CLOCK_NOTE] if one_voice else []
        if chat:
            notes.append(CHAT_NOTE)
        if one_voice and self.assistant is not None and self.assistant.busy:
            notes.append(WEB_NOTE if self.assistant.on_web else MAIL_NOTE)
        assert isinstance(self.model, ChoosingModel)
        session, now = utterance.session_id, self.now()
        t0 = time.monotonic()
        try:
            async with asyncio.timeout(deadline - t0):
                message = await self.model.answer(
                    asked,
                    self.talk.recent(session, now, utterance.unheard),
                    now,
                    "\n".join(notes),
                )
        except TimeoutError:
            return record.done(Outcome.FAILED, TEXT_MODEL_DOWN, reason="out_of_time")
        except ModelError as exc:
            logger.warning("no answer from the model (%s)", exc)
            return record.done(Outcome.FAILED, TEXT_MODEL_DOWN, reason="model_unavailable")
        finally:
            record.model_ms = (record.model_ms or 0) + _ms(t0)
        if self.transcript is not None:
            self.transcript.record(
                record.correlation_id, "model", step=1, reasoning=reasoning_text(message),
                content=message.get("content"), tool_calls=message.get("tool_calls"),
                finish_reason=message.get("finish_reason"),
                completion_tokens=message.get("completion_tokens"),
            )  # fmt: skip
        try:
            examine(message, self.config.model.model)
            said = said_aloud(message)
        except ReasoningError:  # none of it is safe to speak
            said = ""
        if not said:
            return record.done(Outcome.FAILED, TEXT_NO_ANSWER, reason="unspeakable")
        self.talk.answered(session, utterance.seq, said)
        # Not ``no_action``: Moshi mode leaves that text unsaid.
        return record.done(Outcome.EXECUTED, said, reason="chat" if chat else "answer")

    async def _replied(
        self,
        record: _Recorder,
        utterance: UserUtterance,
        tool: str,
        question: str,
        *,
        done: list[str],
    ) -> AgentResult:
        """The model asked or refused, and nothing was changed. The worker says that itself.
        Or it left the request to the assistant; what was read before that is not spoken."""
        if tool == ASK_ASSISTANT:
            assert self.assistant is not None
            # Also in the result: a failure of the assistant is not a failure of the model.
            record.operation = ASK_ASSISTANT
            record.more_asked = bool(done) or question == "something"
            self._handed_over.set()
            began = RequestHandedOver(utterance.session_id, utterance.seq)
            result = await self._hand_over(
                self.assistant, utterance, record,
                on_started=lambda: self.outbox.put_nowait(began),
            )  # fmt: skip
            self.talk.job_done(utterance.session_id, utterance.seq)
            return result
        if tool == CANNOT_DO:
            return record.done(Outcome.DENIED, TEXT_CANNOT, reason="cannot_do")
        said = spoken_answer(question)
        if not said:
            return record.done(Outcome.FAILED, TEXT_FAILED, reason="unspeakable")
        # Not ``no_action``: Moshi mode leaves that text unsaid.
        return record.done(Outcome.EXECUTED, TEXT_QUESTION.format(question=said), reason="question")

    async def _hand_over(
        self,
        assistant: Assistant,
        utterance: UserUtterance,
        record: _Recorder,
        *,
        on_started: Callable[[], None] | None = None,
        web: str | None = None,
    ) -> AgentResult:
        """The owner's words go to the assistant; its result is untrusted data. ``web``: what to
        look up on the web. Such a run only answers, and its answer is not remembered: text from
        the web must not get into a later run that can read email."""
        record.by_pi = True
        before = record.model_ms or 0
        t0 = time.monotonic()
        try:
            if web is not None:
                request = assistant.web_request(record.correlation_id, web, now=self.now())
            else:
                request = assistant.request(
                    record.correlation_id, utterance.text, now=self.now(),
                    active=self.store.active(), history=True,
                )  # fmt: skip
        except ValidationError:
            return record.done(Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason="invalid_request")
        if not assistant.busy and not self.requests.admit(write=False):
            return record.done(Outcome.DENIED, TEXT_RATE_LIMITED, reason="rate_limited")
        try:
            answer = await assistant.ask(request, web=web is not None, on_started=on_started)
        except AssistantFailed as exc:
            if exc.reason == "agent_busy":
                said = f"{exc.spoken} {TEXT_NOTHING_YET}" if record.more_asked else exc.spoken
                return record.done(Outcome.DENIED, said, reason=exc.reason)
            if exc.reason == "not_ready":
                return record.done(Outcome.DENIED, exc.spoken, reason=exc.reason)
            record.model_ms = before + _ms(t0)
            result = record.done(Outcome.FAILED, exc.spoken, reason=exc.reason)
        else:
            record.model_ms = before + _ms(t0)
            if web is not None and (answer.proposal is not None or answer.draft is not None):
                result = record.done(
                    Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason="change_from_web"
                )
            elif answer.proposal is not None:
                result = await self._proposed(answer, utterance, record)
            else:
                result = self._answered(answer, record, web=web is not None)
        if web is not None:
            return result
        # What was held, without its id: nothing that can approve goes into the sandbox.
        assistant.remember(utterance.text, record.offer or result.text, now=self.now())
        return result

    async def _proposed(
        self, answer: AssistantResult, utterance: UserUtterance, record: _Recorder
    ) -> AgentResult:
        """Validate, authorize and hold the change. What the assistant says is not spoken."""
        assert answer.proposal is not None
        if record.more_asked:  # a read-back says nothing about the email
            return record.done(Outcome.DENIED, TEXT_ONE_AT_A_TIME, reason="more_than_one_request")
        args = answer.proposal.arguments.model_dump(exclude_none=True)
        try:
            proposal = validate_arguments(answer.proposal.operation, args)
        except ProposalError as exc:
            return record.done(Outcome.INVALID_PROPOSAL, TEXT_INVALID, reason=exc.reason)
        held = await self._run_call(record, utterance, proposal, step=1, index=0)
        assert isinstance(held, AgentResult)  # the contract has no reads, only writes
        return held

    def _answered(
        self, answer: AssistantResult, record: _Recorder, *, web: bool = False
    ) -> AgentResult:
        said = spoken_answer(without_links(answer.say) if web else answer.say)
        if not said:
            return record.done(Outcome.FAILED, TEXT_UNAVAILABLE, reason="unspeakable")
        if record.more_asked:
            room = MAX_RESULT_TEXT_BYTES - len(TEXT_ONLY_EMAIL.encode()) - 1
            said = f"{cap_spoken(said, room)} {TEXT_ONLY_EMAIL}"
        if answer.status != "ok":
            outcome = Outcome.DENIED if answer.status == "refused" else Outcome.FAILED
            return record.done(outcome, said, reason=f"assistant_{answer.status}")
        if answer.draft is not None:
            return self._save_draft(answer.draft, said, record)
        # Not ``no_action``: a front end may leave that text unsaid.
        return record.done(Outcome.EXECUTED, said, reason="answer")

    def _save_draft(self, draft: Draft, said: str, record: _Recorder) -> AgentResult:
        assert self.config.assistant is not None
        directory = self.config.assistant.drafts_dir
        try:
            path = drafts.save(draft, directory, record.correlation_id, self.now())
        except drafts.DraftTooLong:
            text = TEXT_DRAFT_TOO_LONG.format(platform=drafts.PLATFORMS[draft.platform])
            return record.done(Outcome.FAILED, text, reason="draft_too_long")
        except OSError as exc:
            logger.warning("a draft was not saved (%s)", type(exc).__name__)
            return record.done(Outcome.FAILED, TEXT_DRAFT_NOT_SAVED, reason="draft_not_saved")
        if self.transcript is not None:
            self.transcript.record(record.correlation_id, "draft_saved", path=str(path))
        return record.done(Outcome.EXECUTED, said, reason="draft_saved")

    async def _run_call(
        self,
        record: _Recorder,
        utterance: UserUtterance,
        proposal: Proposal,
        step: int,
        index: int,
        after_result: bool = False,
    ) -> str | AgentResult:
        """One validated call: its result text (a read ran, the loop goes on), or the
        utterance's final answer (a refusal, a held write, a started hand-off)."""
        identity = self.config.identity
        assert identity is not None
        args = proposal.args_dict()
        record.operation = proposal.operation
        record.args_digest = tool_args_digest(args)
        if self.transcript is not None:
            self.transcript.record(
                record.correlation_id, "tool_args", step=step, call_index=index,
                operation=proposal.operation, args=args,
            )  # fmt: skip

        def stop(outcome: Outcome, text: str, reason: str, **kw: Any) -> AgentResult:
            record.call(step, index, outcome.value, reason, **kw)
            decision = kw.get("decision", "not_asked")
            return record.done(outcome, text, reason=reason, decision=decision)

        # 4b. Structural checks only; nothing here matches the owner's words. The
        #     catalog already checked the agent and its action. A hand-off may not
        #     follow a tool result in the same utterance: read data (an email body)
        #     must not be able to start an agent.
        if isinstance(proposal.arguments, DelegateTaskArgs):
            record.agent = proposal.arguments.agent
            if after_result:
                return stop(Outcome.DENIED, TEXT_HANDOFF_AFTER_RESULT, "handoff_after_tool_result")
        if self._over_limit(proposal.operation):
            return stop(Outcome.DENIED, TEXT_RATE_LIMITED, "rate_limited")
        if proposal.operation == DELEGATE_TASK:
            # A hand-off ends the loop: the Pi agent does the long work.
            self.steps.mark_step_complete(record.correlation_id, STEP_HANDOFF_CHECKED)
            record.call(step, index, "handed_off", "handoff_checked")
            return await self._delegate(proposal, record)

        # 5. Authorize this call. The caller context is built from config, never from the
        #    model or a tool result, so neither can change identity or policy.
        t1 = time.monotonic()
        auth = await authorize(
            self.evaluator, proposal.operation, args, identity, utterance.session_id
        )
        policy_ms = _ms(t1)
        record.policy_ms = (record.policy_ms or 0) + policy_ms
        record.rule = auth.rule
        if not auth.allowed:
            # Enrollment and connect links are one-time and private: never logged, never spoken.
            # A denial stops the loop: no further call of this utterance runs.
            text = TEXT_LINK if auth.link else TEXT_DENIED
            return stop(Outcome.DENIED, text, auth.reason, decision="deny", rule=auth.rule,
                        policy_ms=policy_ms)  # fmt: skip

        # 6a. A write that Kei allows is held, not run: the loop pauses with its read-back
        #     and the owner's yes runs it (Confirmer). Nothing after it in this utterance runs.
        if proposal.operation in WRITE_OPERATIONS:
            return stop(Outcome.NEEDS_CONFIRMATION, self._hold(proposal, record), "allow",
                        decision="allow", rule=auth.rule, policy_ms=policy_ms)  # fmt: skip

        # 6b. Run a read: an allowed decision is not a promise that the handler succeeds.
        try:
            text = self.handlers.run(proposal)
        except Exception:
            logger.exception("handler %s failed", proposal.operation)
            return stop(Outcome.FAILED, TEXT_FAILED, "allow", decision="allow", rule=auth.rule,
                        policy_ms=policy_ms)  # fmt: skip
        record.call(step, index, Outcome.EXECUTED.value, "allow", decision="allow",
                    rule=auth.rule, policy_ms=policy_ms)  # fmt: skip
        return text

    def _ran_out(self, record: _Recorder, text: str, reason: str, done: list[str]) -> AgentResult:
        """A loop limit: the fixed text, then what already ran (worker-written read results)."""
        spoken = text if not done else f"{text} So far: {' '.join(done)}"
        outcome = Outcome.EXECUTED if done else Outcome.FAILED
        return record.done(outcome, spoken, reason=reason)

    def _final_answer(
        self, record: _Recorder, message: dict[str, Any], done: list[str], reason: str = ""
    ) -> AgentResult:
        """The model answered in text after its tool calls: that text is the answer
        (owner rule), bounded. Without speakable text, the worker-written read
        results are the answer. With neither (a nudged reply, then nothing), it is
        ``no_action`` with no text, for which the voice says its fallback phrase."""
        text = spoken_answer(_text(message)) or " ".join(done)
        if not text:
            return record.done(Outcome.NO_ACTION, "", reason=reason or "no_tool_call")
        return record.done(
            Outcome.EXECUTED, text, decision="allow", reason=reason or "final_answer"
        )

    def _hold(self, proposal: Proposal, record: _Recorder) -> str:
        """Store a write for the owner's confirmation; return the offer. Its typed id is what
        a front end approves; the text repeats it for the terminal."""
        pending = self.store.add_pending(proposal.operation, proposal.args_dict(), now=self.now())
        record.pending_id = pending.id
        record.offer = offer_text(proposal, pending.held_at)
        suffix = f" To confirm, run: pedro-worker confirm {pending.id}"
        offer = cut_marked(
            record.offer,
            MAX_RESULT_TEXT_BYTES - len(suffix.encode()),
        )
        return offer + suffix

    async def _delegate(self, proposal: Proposal, record: _Recorder) -> AgentResult:
        """``delegate_task``, without Kei. An agent with ``confirm: true`` is held for
        read-back and approval; an unconfirmed one is submitted and answered ``started``."""
        args = proposal.arguments
        assert isinstance(args, DelegateTaskArgs)
        record.agent = args.agent
        # Agentware StepEnforcer: a hand-off only after its check passed (step 4b).
        allowed, _ = self.steps.can_execute(record.correlation_id, DELEGATE_TASK)
        self.steps.reset_session(record.correlation_id)
        if not allowed:
            return record.done(Outcome.DENIED, TEXT_DENIED, reason="step_not_allowed")
        if args.agent not in self.direct_agents:
            if len(describe(proposal)) > MAX_READ_BACK_CHARS:
                return record.done(Outcome.DENIED, TEXT_TOO_LONG, reason="too_long_to_read_back")
            return record.done(
                Outcome.NEEDS_CONFIRMATION, self._hold(proposal, record), reason="held"
            )
        if self.runs is None:
            return record.done(Outcome.FAILED, TEXT_NOT_CONFIGURED, reason="not_configured")

        def finished(done: RunFinished) -> None:
            outcome = Outcome.EXECUTED if done.ok else Outcome.FAILED
            self.outbox.put_nowait(record.done(outcome, done.text, reason=done.kind))

        try:
            record.run_id = await self.runs.start(args.agent, args.request, finished)
        except DelegationFailed as exc:
            refused = exc.kind in ("agent_busy", "too_many_runs")
            return record.done(
                Outcome.DENIED if refused else Outcome.FAILED, exc.spoken, reason=exc.kind
            )
        return record.done(Outcome.STARTED, TEXT_STARTED.format(agent=args.agent), reason="started")

    def _over_limit(self, operation: str) -> bool:
        """Local limits (TOOLS-PLAN 2a), checked before Kei so a looping model cannot
        turn into a stream of Kei calls. The active cap counts the store."""
        if operation in CREATE_OPERATIONS and len(self.store.active()) >= MAX_ACTIVE_ITEMS:
            return True
        # A hand-off changes no owner state: it spends an hourly call, not the write slot;
        # AgentRuns caps how many run at once.
        write = operation in WRITE_OPERATIONS and operation != DELEGATE_TASK
        return not self.limiter.admit(write=write)

    async def run(self, stop: asyncio.Event) -> None:
        """Read utterances from the bridge, answer on the result socket, until ``stop``."""
        results = LineWriter(OwnerSocket.bind(self.config.result_socket))
        await results.start()
        inbox: asyncio.Queue[UserUtterance] = asyncio.Queue(maxsize=self.config.queue_size)
        tasks = []
        if self.assistant is not None and self.config.email_to_assistant:
            tasks.append(asyncio.create_task(self.assistant.prepare()))  # before any request
        tasks += [
            asyncio.create_task(self._read_utterances(inbox)),
            asyncio.create_task(self._process(inbox)),
            asyncio.create_task(self._write_results(results)),
            asyncio.create_task(self._schedule()),
            asyncio.create_task(self._deliver_notices(results)),
            asyncio.create_task(self._delete_old_logs()),
        ]
        try:
            await stop.wait()
        finally:
            tasks += self._answers
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await self.decider.aclose()
            await self.scheduler.aclose()
            if self.runs is not None:
                await self.runs.aclose()
            await results.close()

    async def _schedule(self) -> None:
        """Fire due workflows and reminders every ``schedule_tick_s``. A failed tick is
        logged and retried next tick; a claimed fire is never repeated."""
        while True:
            try:
                self.counters.fires += len(await self.scheduler.tick())
            except Exception:
                logger.exception("scheduler tick failed")
            await asyncio.sleep(self.config.schedule_tick_s)

    async def _read_utterances(self, inbox: asyncio.Queue[UserUtterance]) -> None:
        path = self.config.utterance_socket
        while True:
            try:
                check_owner_socket(path)
                reader, writer = await asyncio.open_unix_connection(path, limit=MAX_LINE_BYTES)
            except OSError as exc:
                logger.info("bridge socket not ready (%s); retrying", type(exc).__name__)
                await asyncio.sleep(self.config.reconnect_delay_s)
                continue
            self.counters.connects += 1
            try:
                while line := await reader.readline():
                    self._accept_line(line, inbox)
            except (ValueError, OSError):
                # A line over the limit (asyncio raises ValueError) or a reset socket.
                self.counters.lines_rejected += 1
            finally:
                writer.close()
            await asyncio.sleep(self.config.reconnect_delay_s)

    def _accept_line(self, line: bytes, inbox: asyncio.Queue[UserUtterance]) -> None:
        try:
            event = decode_line(line)
        except DecodeError:
            self.counters.lines_rejected += 1
            return
        if not isinstance(event, UserUtterance):
            self.counters.lines_rejected += 1  # only utterances belong on this socket
            return
        self.counters.utterances_received += 1

        def dropped() -> None:
            self.counters.utterances_dropped_queue_full += 1

        offer(inbox, event, dropped)

    async def _process(self, inbox: asyncio.Queue[UserUtterance]) -> None:
        while True:
            utterance = await inbox.get()
            if self.assistant is not None:
                # A run takes a while. The next request must hear that at once, not wait.
                handed_over = self._handed_over = asyncio.Event()
                answer = asyncio.create_task(self._answer(utterance))
                self._answers.add(answer)
                answer.add_done_callback(self._answers.discard)
                if self.config.email_to_assistant:
                    # The model still takes one phrase at a time, in order.
                    answer.add_done_callback(lambda _, done=handed_over: done.set())  # type: ignore[misc]
                    await handed_over.wait()
                continue
            result = await self.handle(utterance)
            # No await between handle() returning and this put: a run's final result,
            # put by its background task, always lands after its "started".
            self.outbox.put_nowait(result)

    async def _answer(self, utterance: UserUtterance) -> None:
        try:
            result = await self.handle(utterance)
        except Exception:
            logger.exception("request %s/%d failed", utterance.session_id, utterance.seq)
            result = AgentResult(
                utterance.session_id, utterance.seq, uuid.uuid4().hex[:16], None,
                Outcome.FAILED, TEXT_FAILED,
            )  # fmt: skip
        self.outbox.put_nowait(result)

    async def _write_results(self, results: LineWriter) -> None:
        while True:
            await self._send(results, await self.outbox.get())

    async def _send(self, results: LineWriter, event: WorkerEvent) -> bool:
        """``False``: no front end took it. One at a time, so the count is this event's."""
        async with self._sending:
            before = results.counters.sent
            await results.write(encode_line(event))
            return results.counters.sent > before

    async def _deliver_notices(self, results: LineWriter) -> None:
        """Send what is due, oldest first. A notice stays in the store until a connected
        front end has taken it, also across a restart.

        A crash between the two can send it again. It then has the same
        ``notification_id``, by which a front end knows it has already said it.
        """
        while True:
            try:
                for notice in self.store.notices():
                    event = _notification(notice, self.now())
                    if not await self._send(results, event):
                        break
                    self.store.notice_taken(notice.key)
                    self._delivered(notice, event)
            except Exception:
                logger.exception("delivering what is due failed; trying again")
            await asyncio.sleep(self.config.reconnect_delay_s)

    def _delivered(self, notice: Notice, event: Notification) -> None:
        identity = self.config.identity
        self.audit.record(
            event_entry(
                session_id=f"fire-{notice.key}"[:64],
                subject=identity.user_id if identity else "",
                operation=None, args_digest=None, decision="not_asked", reason="delivery",
                rule="", outcome="delivered", correlation_id=notice.correlation_id,
            )
        )  # fmt: skip
        if self.transcript is not None:
            self.transcript.record(
                notice.correlation_id, "notification", notification_id=notice.key, text=event.text
            )

    async def _delete_old_logs(self) -> None:
        """What debugging saved, also after it was turned off again. An open
        ``TranscriptLog`` deletes its own old entries."""
        while True:
            now = datetime.now(UTC)
            if self._pi_logs is not None:
                prune_pi_logs(self._pi_logs, now=now)
            if self.transcript is None and self.config.transcript_log is not None:
                prune_transcript(self.config.transcript_log, now=now)
            await asyncio.sleep(PRUNE_EVERY.total_seconds())


def _owner_said(utterance: UserUtterance) -> dict[str, Any]:
    return {
        "speaker": "owner", "session_id": utterance.session_id, "seq": utterance.seq,
        "text": utterance.text,
    }  # fmt: skip


def _notification(notice: Notice, now: datetime) -> Notification:
    late = ""
    if (now - notice.due_at).total_seconds() > LATE_AFTER_S:
        due = notice.due_at
        day = "" if due.date() == now.date() else f"{due:%B} {due.day} at "
        late = f" from {day}{due:%H:%M}"
    kind = NotificationKind(notice.kind)
    if kind is NotificationKind.REMINDER:
        text = f"Reminder{late}: {notice.text}"
    else:
        text = f"This is{late}. {notice.text}" if late else notice.text
    return Notification(notice.key, notice.correlation_id, kind, cap_spoken(text))


class _Recorder:
    """Collects metadata while one utterance is handled, then writes one audit entry."""

    def __init__(
        self,
        worker: Worker,
        utterance: UserUtterance,
        correlation_id: str,
        identity: Identity | None,
    ) -> None:
        self.worker = worker
        self.utterance = utterance
        self.correlation_id = correlation_id
        self.subject = pseudonym(identity.user_id) if identity else ""
        self.operation: str | None = None
        self.args_digest: str | None = None
        self.rule = ""
        self.model_ms: int | None = None
        self.policy_ms: int | None = None
        self.reasoning_chars: int | None = None
        self.reasoning_digest: str | None = None
        self.agent: str | None = None
        self.run_id: str | None = None
        self.pending_id: str | None = None
        self.by_pi = False
        """The assistant has the request, so a model's words in the result are its."""
        self.more_asked = False
        """The phrase also asks for something that the assistant is not there for."""
        self.offer = ""
        """What a held change offers, without its id."""

    def call(
        self,
        step: int,
        index: int,
        outcome: str,
        reason: str,
        *,
        decision: str = "not_asked",
        rule: str = "",
        policy_ms: int | None = None,
    ) -> None:
        """One audit entry per tool call, linked to the utterance's by ``correlation_id``."""
        transcript = self.worker.transcript
        if transcript is not None:
            transcript.record(
                self.correlation_id, "tool_call", step=step, call_index=index,
                operation=self.operation, outcome=outcome, reason=reason, decision=decision,
            )  # fmt: skip
        self.worker.audit.record(
            AuditEntry(
                ts=datetime.now(UTC).isoformat(timespec="milliseconds"),
                correlation_id=self.correlation_id,
                session_id=self.utterance.session_id,
                utterance_seq=self.utterance.seq,
                subject=self.subject,
                operation=self.operation,
                args_digest=self.args_digest,
                decision=decision,
                reason_class=reason,
                rule=rule,
                outcome=outcome,
                model_ms=None,
                policy_ms=policy_ms,
                agent=self.agent if self.operation == DELEGATE_TASK else None,
                run_id=self.run_id if self.operation == DELEGATE_TASK else None,
                step=step,
                call_index=index,
            )
        )

    def _written_by(self, reason: str) -> str:
        """The model whose words these are, or ``fixed`` for the worker's own sentences."""
        if reason not in MODEL_WROTE and not reason.startswith("assistant_"):
            return "fixed"
        return "pi" if self.by_pi else self.worker.config.model.model

    def done(
        self, outcome: Outcome, text: str, *, reason: str, decision: str = "not_asked"
    ) -> AgentResult:
        counters = self.worker.counters
        setattr(counters, outcome.value, getattr(counters, outcome.value) + 1)
        if self.worker.transcript is not None:
            self.worker.transcript.record(
                self.correlation_id, "answer", outcome=outcome.value, reason=reason, text=text,
                written_by=self._written_by(reason),
            )  # fmt: skip
        self.worker.audit.record(
            AuditEntry(
                ts=datetime.now(UTC).isoformat(timespec="milliseconds"),
                correlation_id=self.correlation_id,
                session_id=self.utterance.session_id,
                utterance_seq=self.utterance.seq,
                subject=self.subject,
                operation=self.operation,
                args_digest=self.args_digest,
                decision=decision,
                reason_class=reason,
                rule=self.rule,
                outcome=outcome.value,
                model_ms=self.model_ms,
                policy_ms=self.policy_ms,
                reasoning_chars=self.reasoning_chars,
                reasoning_digest=self.reasoning_digest,
                agent=self.agent,
                run_id=self.run_id,
            )
        )
        logger.info(
            "utterance %s/%d: %s (%s)%s",
            self.utterance.session_id,
            self.utterance.seq,
            outcome.value,
            reason,
            f" agent={self.agent} run_id={self.run_id}" if self.agent else "",
        )
        return AgentResult(
            session_id=self.utterance.session_id,
            utterance_seq=self.utterance.seq,
            correlation_id=self.correlation_id,
            operation=self.operation,
            outcome=outcome,
            text=cap_spoken(text),
            pending_id=self.pending_id if outcome is Outcome.NEEDS_CONFIRMATION else None,
        )


def _ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


MAX_TOOL_RESULT_CHARS = 2000
"""A tool result goes back to the model bounded, as data inside a JSON object."""


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _assistant_turn(calls: list[tuple[str, Proposal]]) -> dict[str, Any]:
    """The model's turn as the worker validated it: no raw model text or arguments."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": p.operation, "arguments": json.dumps(p.args_dict())},
            }
            for call_id, p in calls
        ],
    }


def _tool_result(call_id: str, operation: str, text: str) -> dict[str, Any]:
    """A read's result for the next step. Untrusted data: bounded, labelled, and never
    used for identity or policy (both come from config on every call)."""
    body = {"operation": operation, "result": text[:MAX_TOOL_RESULT_CHARS], "untrusted": True}
    return {"role": "tool", "tool_call_id": call_id, "content": json.dumps(body)}
