from pathlib import Path

import pytest

from pedro_protocol import (
    MAX_LINE_BYTES,
    MAX_RESULT_TEXT_BYTES,
    MAX_UTTERANCE_TEXT_BYTES,
    AgentResult,
    DecodeError,
    EncodeError,
    Notification,
    NotificationKind,
    Outcome,
    RequestHandedOver,
    RequestTaken,
    SttSource,
    UserUtterance,
    decode_line,
    encode_line,
)

GOLDEN = Path(__file__).parent.parent / "fixtures" / "user_utterance.v3.jsonl"


def sample(**overrides: object) -> UserUtterance:
    fields: dict[str, object] = {
        "session_id": "s-0001",
        "seq": 1,
        "started_ms": 120,
        "ended_ms": 2480,
        "text": "check my email every day at 3pm",
        "source": SttSource.FIXTURE,
    }
    fields.update(overrides)
    return UserUtterance(**fields)  # type: ignore[arg-type]


def test_round_trip() -> None:
    line = encode_line(sample())
    assert line.endswith(b"\n")
    assert decode_line(line) == sample()


def test_golden_v3_line_is_stable() -> None:
    golden = GOLDEN.read_bytes().splitlines(keepends=True)[0]
    assert encode_line(sample()) == golden
    assert decode_line(golden) == sample()


def test_every_golden_utterance_decodes_and_round_trips() -> None:
    """Step 14 appends two delegation utterances: a dinner plan; dinner that asks the calendar."""
    lines = GOLDEN.read_bytes().splitlines(keepends=True)
    assert len(lines) == 3
    texts = []
    for line in lines:
        event = decode_line(line)
        assert isinstance(event, UserUtterance)
        assert encode_line(event) == line
        texts.append(event.text)
    assert "dinner agent" in texts[1]
    assert "calendar" in texts[2]


def test_rejects_unknown_version() -> None:
    # Older versions are refused: an older reader would refuse started/needs_confirmation.
    for old in (1, 2, 4):
        with pytest.raises(DecodeError, match=f"unsupported schema_version {old}"):
            decode_line(f'{{"schema_version":{old},"event":{{"type":"user_utterance"}}}}')
    with pytest.raises(DecodeError, match="schema_version"):
        decode_line('{"schema_version":true,"event":{}}')


def test_rejects_unknown_type_and_fields() -> None:
    with pytest.raises(DecodeError, match="unknown event type"):
        decode_line('{"schema_version":3,"event":{"type":"run_shell","cmd":"ls"}}')
    extra = encode_line(sample()).replace(b'"source":"fixture"', b'"source":"fixture","admin":true')
    with pytest.raises(DecodeError, match="fields"):
        decode_line(extra)
    as_bool = encode_line(sample()).replace(b'"seq":1', b'"seq":true')
    with pytest.raises(DecodeError, match="integer"):
        decode_line(as_bool)


def test_enforces_limits() -> None:
    with pytest.raises(EncodeError):
        encode_line(sample(text="a" * (MAX_UTTERANCE_TEXT_BYTES + 1)))
    with pytest.raises(DecodeError, match="limit"):
        decode_line(b"x" * (MAX_LINE_BYTES + 1))
    zero_seq = encode_line(sample()).replace(b'"seq":1', b'"seq":0')
    with pytest.raises(DecodeError, match="seq starts at 1"):
        decode_line(zero_seq)


AGENT_GOLDEN = Path(__file__).parent.parent / "fixtures" / "agent_result.v3.jsonl"


def agent_result(**overrides: object) -> AgentResult:
    fields: dict[str, object] = {
        "session_id": "s-0001",
        "utterance_seq": 2,
        "correlation_id": "0123456789abcdef",
        "operation": "schedule_workflow",
        "outcome": Outcome.EXECUTED,
        "text": "Fixture only: wf-1 would read your email summary every day at 15:00. "
        "Nothing was saved.",
    }
    fields.update(overrides)
    return AgentResult(**fields)  # type: ignore[arg-type]


def test_agent_result_golden_and_round_trip() -> None:
    golden = AGENT_GOLDEN.read_bytes()
    assert encode_line(agent_result()) == golden
    assert decode_line(golden) == agent_result()
    none = agent_result(operation=None, outcome=Outcome.NO_ACTION, text="")
    assert decode_line(encode_line(none)) == none


def test_agent_result_rejects_unknown_outcome_fields_and_long_text() -> None:
    golden = AGENT_GOLDEN.read_bytes()
    with pytest.raises(DecodeError, match="outcome"):
        decode_line(golden.replace(b'"executed"', b'"maybe"'))
    with pytest.raises(DecodeError, match="fields"):
        decode_line(golden.replace(b'"text":', b'"args":{},"text":'))
    with pytest.raises(EncodeError):
        encode_line(agent_result(text="a" * (MAX_RESULT_TEXT_BYTES + 1)))


def test_needs_confirmation_round_trips() -> None:
    pending = agent_result(
        outcome=Outcome.NEEDS_CONFIRMATION,
        text="To confirm, run: pedro-worker confirm p-1a2b3c4d",
    )
    assert decode_line(encode_line(pending)) == pending


def test_started_round_trips_v3() -> None:
    event = AgentResult(
        "s-1", 4, "c1", "delegate_task", Outcome.STARTED, "On it, I asked the calendar agent."
    )
    line = encode_line(event)
    assert line.startswith(b'{"schema_version":3,')
    assert b'"outcome":"started"' in line
    assert decode_line(line) == event


def test_pending_id_is_a_field_and_absent_when_there_is_none() -> None:
    """Additive in v3: a result without one keeps its exact bytes (the golden line above)."""
    held = agent_result(outcome=Outcome.NEEDS_CONFIRMATION, pending_id="p-1a2b3c4d")
    line = encode_line(held)
    assert line.endswith(b',"pending_id":"p-1a2b3c4d"}}\n')
    assert decode_line(line) == held
    assert b"pending_id" not in encode_line(agent_result(outcome=Outcome.NEEDS_CONFIRMATION))


def test_pending_id_is_only_for_a_held_change() -> None:
    with pytest.raises(EncodeError, match="pending_id"):
        encode_line(agent_result(outcome=Outcome.EXECUTED, pending_id="p-1a2b3c4d"))
    for wrong in ("", "p-1a2b3c4", "p-1A2B3C4D", "wf-1", "p-1a2b3c4d\n"):
        with pytest.raises(EncodeError, match="pending_id"):
            encode_line(agent_result(outcome=Outcome.NEEDS_CONFIRMATION, pending_id=wrong))
    line = encode_line(agent_result(outcome=Outcome.NEEDS_CONFIRMATION, pending_id="p-1a2b3c4d"))
    for value in (b"null", b"7"):
        with pytest.raises(DecodeError, match="pending_id"):
            decode_line(line.replace(b'"p-1a2b3c4d"', value))


NOTIFICATION_GOLDEN = Path(__file__).parent.parent / "fixtures" / "notification.v3.jsonl"


def notification(**overrides: object) -> Notification:
    fields: dict[str, object] = {
        "notification_id": "wf-3@once",
        "correlation_id": "0123456789abcdef",
        "kind": NotificationKind.REMINDER,
        "text": "Reminder: stretch",
    }
    fields.update(overrides)
    return Notification(**fields)  # type: ignore[arg-type]


def test_notification_golden_and_round_trip() -> None:
    reminder, workflow = NOTIFICATION_GOLDEN.read_bytes().splitlines(keepends=True)
    assert encode_line(notification()) == reminder
    assert decode_line(reminder) == notification()
    decoded = decode_line(workflow)
    assert isinstance(decoded, Notification)
    assert decoded.kind is NotificationKind.WORKFLOW
    assert encode_line(decoded) == workflow


def test_notification_rejects_bad_fields_and_limits() -> None:
    golden = encode_line(notification())
    with pytest.raises(DecodeError, match="kind"):
        decode_line(golden.replace(b'"reminder"', b'"approval"'))
    with pytest.raises(DecodeError, match="fields"):
        decode_line(golden.replace(b'"text":', b'"pending_id":"p-1a2b3c4d","text":'))
    for field, value in (
        ("notification_id", ""),
        ("notification_id", "a" * 65),
        ("correlation_id", ""),
        ("text", ""),
        ("text", "a" * (MAX_RESULT_TEXT_BYTES + 1)),
    ):
        with pytest.raises(EncodeError, match=field):
            encode_line(notification(**{field: value}))


def test_request_taken_round_trips_and_is_strict() -> None:
    for own_words in (True, False):
        line = encode_line(RequestTaken("s-1", 3, own_words))
        assert decode_line(line) == RequestTaken("s-1", 3, own_words)
    with pytest.raises(DecodeError, match="own_words"):
        decode_line(line.replace(b'"own_words":false', b'"own_words":1'))
    with pytest.raises(DecodeError, match="fields"):
        decode_line(line.replace(b'"utterance_seq"', b'"text":"x","utterance_seq"'))
    for bad in (RequestTaken("", 1), RequestTaken("s" * 65, 1), RequestTaken("s-1", 0)):
        with pytest.raises(EncodeError):
            encode_line(bad)


def test_request_handed_over_round_trips_and_is_strict() -> None:
    line = encode_line(RequestHandedOver("s-1", 3))
    assert decode_line(line) == RequestHandedOver("s-1", 3)
    with pytest.raises(DecodeError, match="fields"):
        decode_line(line.replace(b'"utterance_seq"', b'"text":"x","utterance_seq"'))
    for bad in [RequestHandedOver(*x) for x in (("", 1), ("s" * 65, 1), ("s-1", 0))]:
        with pytest.raises(EncodeError):
            encode_line(bad)


def test_lines_from_before_the_hand_over_are_still_read() -> None:
    old = (
        b'{"schema_version":3,"event":{"type":"request_taken","session_id":"s-1",'
        b'"utterance_seq":3,"own_words":false}}\n'
    )
    assert decode_line(old) == RequestTaken("s-1", 3)
    assert encode_line(RequestTaken("s-1", 3)) == old
