from dataclasses import replace

import pytest

from codexsync.handoff import (
    FileMark, HandoffError, HandoffRecord, STATE_HANDED_OFF, _parse, delivery, superseded_by,
)


def test_metadata_receipt_requires_the_exact_publication_and_survives_round_trip():
    mark = FileMark(10, "a" * 64)
    record = HandoffRecord("a", STATE_HANDED_OFF, "now", handoff_id="one",
                           publications={"projects": mark})
    payload = record.to_json()
    assert payload["format"] == "codexsync-handoff-v2"
    assert _parse(payload, expected_machine="a") == record
    assert not delivery(record, {}, {}).delivered
    assert not delivery(record, {}, {"projects": FileMark(10, "b" * 64)}).delivered
    assert delivery(record, {}, {"projects": mark}).delivered


def test_legacy_record_stays_v1_and_damaged_receipts_are_rejected():
    legacy = HandoffRecord("a", STATE_HANDED_OFF, "now")
    assert legacy.to_json()["format"] == "codexsync-handoff-v1"
    assert _parse(legacy.to_json(), expected_machine="a") == legacy
    with pytest.raises(HandoffError):
        _parse(replace(legacy, publications={"unknown": FileMark(1, "bad")}).to_json(), expected_machine="a")


def test_a_peer_can_supersede_metadata_only_after_accepting_it_and_publishing_the_same_kinds():
    a = HandoffRecord("a", STATE_HANDED_OFF, "now", handoff_id="one",
                      publications={"projects": FileMark(1, "a" * 64)})
    b = HandoffRecord("b", STATE_HANDED_OFF, "now", handoff_id="two",
                      accepted={"a": "one"}, publications={"projects": FileMark(1, "b" * 64)})
    assert superseded_by(a, [a, replace(b, publications={})]) is None
    assert superseded_by(a, [a, replace(b, accepted={})]) is None
    assert superseded_by(a, [a, b]) == b
