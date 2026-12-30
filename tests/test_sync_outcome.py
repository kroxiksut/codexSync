from codexsync.sync_outcome import StageState, SyncFacts, assess_sync
from codexsync.app import HandoffResult
from codexsync.preflight import SessionVisibility
from codexsync.sqlite_audit import PlacementStatus


def test_a_successful_transfer_does_not_prove_codex_readiness_or_remote_freshness():
    result = assess_sync(SyncFacts(pending=("B",), delivery_confirmed=True,
                                   acknowledged=("B",), catalogue_available=True))
    assert result.delivery is StageState.VERIFIED
    assert result.application is StageState.VERIFIED
    assert result.catalogue is StageState.VERIFIED
    assert result.freshness is StageState.UNKNOWN
    assert result.readiness is StageState.UNKNOWN
    assert not result.needs_attention


def test_accepting_an_undelivered_generation_cannot_report_success():
    result = assess_sync(SyncFacts(pending=("B",), delivery_confirmed=False,
                                   catalogue_available=True))
    assert result.delivery is StageState.DEFERRED
    assert result.application is StageState.DEFERRED
    assert result.needs_attention


def test_failed_steps_and_old_catalogue_paths_are_separate_evidence():
    result = assess_sync(SyncFacts(pending=("B",), delivery_confirmed=True,
                                   deferred=("B",), failed_steps=("projects",),
                                   catalogue_available=True, catalogue_issues=2))
    assert result.delivery is StageState.VERIFIED
    assert result.application is StageState.FAILED
    assert result.catalogue is StageState.PARTIAL
    assert result.needs_attention


def test_missing_catalogue_and_working_source_are_unknown():
    result = assess_sync(SyncFacts(catalogue_available=False, working_sources=("B",)))
    assert result.delivery is StageState.NOT_APPLICABLE
    assert result.catalogue is StageState.UNKNOWN
    assert result.freshness is StageState.PARTIAL
    assert result.needs_attention


def test_result_does_not_confuse_processed_and_acknowledged_generations():
    result = HandoffResult("A", ("B",), 1, 2, False, None, pending_sources=("B",),
                           deferred=("B",), delivery_confirmed=False,
                           visibility=SessionVisibility(PlacementStatus.AVAILABLE))
    assert result.assessment.delivery is StageState.DEFERRED
    assert result.assessment.application is StageState.DEFERRED
    assert result.needs_attention


def test_a_failed_visibility_check_does_not_claim_application_failed():
    result = HandoffResult("A", (), 1, 1, False, None, steps_not_done=("visibility",))
    assert result.assessment.application is StageState.VERIFIED
    assert result.assessment.catalogue is StageState.UNKNOWN
    assert result.needs_attention


def test_a_confirmed_but_unacknowledged_generation_is_not_complete():
    result = assess_sync(SyncFacts(pending=("B", "C"), delivery_confirmed=True,
                                   acknowledged=("B",), catalogue_available=True))
    assert result.delivery is StageState.VERIFIED
    assert result.application is StageState.UNKNOWN
    assert result.needs_attention


def test_cli_reports_all_stages_without_claiming_ui_readiness(capsys):
    from codexsync.cli import _print_handoff_result

    result = HandoffResult("A", (), 0, 0, False, None,
                           visibility=SessionVisibility(PlacementStatus.AVAILABLE))
    _print_handoff_result(result)
    output = capsys.readouterr().out
    assert "catalogue: verified" in output
    assert "freshness: unknown" in output
    assert "readiness: unknown" in output
