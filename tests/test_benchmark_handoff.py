"""Process I/O counts are observations, never inferred from fixture sizes."""
from scripts.experiments.benchmark_handoff import io_difference


def test_io_difference_preserves_unavailable_and_counter_reset():
    assert io_difference(None, (10, 20)) is None
    assert io_difference((10, 20), None) is None
    assert io_difference((10, 20), (9, 25)) is None
    assert io_difference((10, 20), (17, 25)) == {"read_bytes": 7, "written_bytes": 5}
