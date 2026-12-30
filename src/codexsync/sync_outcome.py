"""Interpret a completed sync without treating a file copy as Codex readiness."""
from dataclasses import dataclass
from enum import Enum


class StageState(str, Enum):
    VERIFIED = "verified"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    DEFERRED = "deferred"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True, slots=True)
class SyncFacts:
    """Observations from this run. None means the check was not performed."""

    pending: tuple[str, ...] = ()
    delivery_confirmed: bool | None = None
    acknowledged: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    failed_steps: tuple[str, ...] = ()
    held_chats: int = 0
    held_files: int = 0
    chats_not_loaded: int = 0
    waiting_metadata: int = 0
    catalogue_available: bool | None = None
    catalogue_issues: int = 0
    working_sources: tuple[str, ...] = ()
    unreadable_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncAssessment:
    delivery: StageState
    application: StageState
    catalogue: StageState
    freshness: StageState
    readiness: StageState

    @property
    def needs_attention(self) -> bool:
        # Live remote freshness and UI readiness cannot be proved by this
        # process. Their inherent uncertainty is displayed without making
        # every otherwise successful transfer a failed transfer.
        return (
            self.delivery in {StageState.DEFERRED, StageState.UNKNOWN}
            or self.application in {StageState.DEFERRED, StageState.FAILED, StageState.PARTIAL, StageState.UNKNOWN}
            or self.catalogue is not StageState.VERIFIED
            or self.freshness is StageState.PARTIAL
        )

    def stages(self) -> tuple[tuple[str, StageState], ...]:
        return (("delivery", self.delivery), ("application", self.application),
                ("catalogue", self.catalogue), ("freshness", self.freshness),
                ("readiness", self.readiness))


def assess_sync(facts: SyncFacts) -> SyncAssessment:
    if not facts.pending:
        delivery = StageState.NOT_APPLICABLE
    elif facts.delivery_confirmed is False:
        delivery = StageState.DEFERRED
    elif facts.delivery_confirmed is True:
        delivery = StageState.VERIFIED
    else:
        delivery = StageState.UNKNOWN

    if facts.failed_steps:
        application = StageState.FAILED
    elif facts.deferred or delivery is StageState.DEFERRED:
        application = StageState.DEFERRED
    elif facts.held_chats or facts.held_files or facts.chats_not_loaded or facts.waiting_metadata:
        application = StageState.PARTIAL
    elif facts.pending and (delivery is not StageState.VERIFIED
                            or set(facts.pending) != set(facts.acknowledged)):
        application = StageState.UNKNOWN
    else:
        application = StageState.VERIFIED

    catalogue = (
        StageState.UNKNOWN if facts.catalogue_available is not True else
        StageState.PARTIAL if facts.catalogue_issues else StageState.VERIFIED
    )
    # A delivered publication is a snapshot, even if its producer last
    # reported that it had stopped working. The live remote state is unknown.
    freshness = StageState.PARTIAL if facts.working_sources or facts.unreadable_sources else StageState.UNKNOWN
    return SyncAssessment(delivery, application, catalogue, freshness, StageState.UNKNOWN)
