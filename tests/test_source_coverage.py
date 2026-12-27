"""A mirror comparison describes only the source actually observed here."""
from types import SimpleNamespace

from codexsync.semantic_merge import BranchRelation
from codexsync.semantic_transfer import TransferAction, TransferItem, source_coverage


def test_source_coverage_counts_branches_before_scope_and_direction() -> None:
    def item(relation, local="local", remote="remote", action=TransferAction.NOOP):
        return TransferItem("hash", relation, action, local, remote, 1, 1)

    plan = SimpleNamespace(created_at_utc="observed", volatile=True, codes=("LOCAL_BRANCH_WITHOUT_ID",), items=(
        item(BranchRelation.IDENTICAL),
        item(BranchRelation.FAST_FORWARD_REMOTE, remote=""),
        item(BranchRelation.FAST_FORWARD_REMOTE, action=TransferAction.OUT_OF_SCOPE),
        item(BranchRelation.FAST_FORWARD_LOCAL),
        item(BranchRelation.DIVERGED),
        item(BranchRelation.INVALID),
        item(BranchRelation.FAST_FORWARD_LOCAL, local=""),
    ))
    result = source_coverage(plan)
    assert (result.identical, result.local_only, result.local_ahead, result.mirror_ahead,
            result.diverged, result.unknown) == (1, 1, 1, 1, 1, 1)
    assert result.local_unidentified and result.volatile
    assert result.observed_at_utc == "observed"
