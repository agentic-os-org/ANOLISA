"""Evidence-state regressions for the benchmark HTML report helpers.

The report must distinguish a recorded zero from a missing counter and must
not treat an unrecorded process status or an uncomputable resource slope as a
healthy result.
"""

from __future__ import annotations

import sys
from pathlib import Path

SINGLE_RUN_DIR = Path(__file__).parents[1] / "single_run"
if str(SINGLE_RUN_DIR) not in sys.path:
    sys.path.insert(0, str(SINGLE_RUN_DIR))

import plot_metrics  # noqa: E402


def test_process_status_prefers_summary_and_requires_every_sample() -> None:
    columns = {"process_alive": [1.0, 1.0, 0.0]}
    assert plot_metrics.process_status({"process_survived": True}, columns, False) is True
    assert plot_metrics.process_status({"process_survived": False}, columns, False) is False
    assert plot_metrics.process_status({}, columns, False) is False
    assert plot_metrics.process_status({}, {"process_alive": [1.0, 1.0]}, False) is True
    assert plot_metrics.process_status({}, {"process_alive": [1.0, None]}, False) is True
    assert plot_metrics.process_status({}, {"process_alive": [1.0, 0.0]}, False) is False


def test_process_status_without_evidence_is_unknown() -> None:
    assert plot_metrics.process_status({}, {}, False) is None
    assert plot_metrics.process_status({}, {"process_alive": [None]}, False) is None
    assert plot_metrics.process_status({}, {}, True) is False
    assert plot_metrics.process_status({"process_survived": True}, {}, True) is False


def test_counter_kpi_state_distinguishes_missing_zero_and_positive() -> None:
    assert plot_metrics.counter_kpi_state(None) == ("—", "warning", "未记录")
    assert plot_metrics.counter_kpi_state(0.0) == ("0", "good", "无")
    assert plot_metrics.counter_kpi_state(3.0) == ("3", "warning", "有")
    assert plot_metrics.counter_kpi_state(3.0, "critical") == ("3", "critical", "有")


def test_counter_kpi_delta_requires_two_observed_samples() -> None:
    assert plot_metrics.counter_kpi_delta(None) is None
    assert plot_metrics.counter_kpi_delta([None, 7, None]) is None
    assert plot_metrics.counter_kpi_delta([3, None, 5]) == 2
    assert plot_metrics.counter_kpi_delta([5, 5]) == 0


def test_drop_delta_requires_core_counters_and_two_samples() -> None:
    assert plot_metrics.drop_delta({}) is None
    assert plot_metrics.drop_delta({"ring_buffer_dropped": [0.0, 0.0]}) is None
    assert (
        plot_metrics.drop_delta(
            {
                "ring_buffer_dropped": [0.0, 2.0],
                "channel_dropped": [0.0, 1.0],
            }
        )
        == 3.0
    )
    assert (
        plot_metrics.drop_delta(
            {
                "ring_buffer_dropped": [0.0, 2.0],
                "channel_dropped": [0.0, 1.0],
                "ffi_dropped": [0.0, 4.0],
            }
        )
        == 7.0
    )
    assert (
        plot_metrics.drop_delta(
            {
                "ring_buffer_dropped": [0.0, 2.0],
                "channel_dropped": [0.0, 1.0],
                "ffi_dropped": [4.0],
            }
        )
        is None
    )


def test_loss_state_classifies_missing_clean_and_incomplete() -> None:
    assert plot_metrics.loss_state({})[0] == "missing"
    assert plot_metrics.loss_state({"eviction_count": [0.0, 0.0]})[0] == "insufficient"
    assert (
        plot_metrics.loss_state(
            {
                "ring_buffer_dropped": [0.0, 0.0],
                "channel_dropped": [0.0, 0.0],
            }
        )
        == ("clean", "无丢失")
    )
    assert (
        plot_metrics.loss_state(
            {
                "ring_buffer_dropped": [0.0],
                "channel_dropped": [0.0],
            }
        )[0]
        == "insufficient"
    )
    assert (
        plot_metrics.loss_state(
            {
                "ring_buffer_dropped": [0.0, 2.0],
                "channel_dropped": [0.0, 0.0],
            }
        )[0]
        == "insufficient"
    )
