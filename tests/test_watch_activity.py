from datetime import datetime
from unittest.mock import patch

from compressor import activity
from compressor.activity import ActivityMonitor, ActivitySample, evaluate_activity


def test_local_time_window_allows_overnight_and_excludes_end():
    sample = ActivitySample(10, 20, None, 3600)
    options = dict(start_minute=23 * 60, end_minute=6 * 60)
    for hour, result in [(22, "wait"), (23, "preset"), (0, "preset"), (5, "preset"), (6, "wait")]:
        assert evaluate_activity(sample, **options, now=datetime(2025, 3, 4, hour)).action == result
    for hour, result in [(8, "wait"), (9, "preset"), (10, "wait")]:
        assert evaluate_activity(sample, start_minute=540, end_minute=600,
                                 now=datetime(2025, 3, 4, hour)).action == result


def test_idle_requires_real_activity_sensor_and_load_check():
    assert evaluate_activity(ActivitySample(15, 0), idle_minutes=5).action == "wait"
    assert evaluate_activity(ActivitySample(15, 0, None, 299), idle_minutes=5).action == "wait"
    assert evaluate_activity(ActivitySample(15, 0, None, 300), idle_minutes=5).action == "preset"
    assert evaluate_activity(ActivitySample(80, 0, None, 600), policy="idle", idle_minutes=5).action == "wait"
    assert evaluate_activity(ActivitySample(0), idle_minutes=0, use_gpu=False).action == "preset"


def test_policy_tracks_relevant_devices_and_unknown_measurements():
    sample = ActivitySample(20, 76, 80, 900)
    assert evaluate_activity(sample, policy="minimum").action == "minimum"
    assert evaluate_activity(sample, policy="wait").action == "wait"
    assert evaluate_activity(sample, use_gpu=False).action == "preset"
    assert evaluate_activity(sample, use_gpu=False, use_npu=True).action == "wait"
    assert evaluate_activity(ActivitySample(), policy="minimum").action == "wait"
    assert evaluate_activity(ActivitySample(80, None)).action == "wait"
    partial = evaluate_activity(ActivitySample(20, None))
    assert partial.action == "preset" and "GPU 负载不可读" in partial.reason
    assert evaluate_activity(ActivitySample(70, 0)).action == "wait"
    assert evaluate_activity(ActivitySample(69.99, 0)).action == "preset"


def test_external_cpu_accounts_for_children_created_within_interval():
    old = (400., 100.), {(30, 100.): 68.}, 200.
    new = (440., 102.), {(30, 100.): 73., (31, 201.): 7.}, 210.
    assert activity._external_cpu(old, new) == 65
    assert activity._external_cpu(None, new) is None
    assert activity._external_cpu(old, old) is None


def test_external_engines_separate_processes_node_load_and_explicit_npu_type():
    def row(pid, index, kind, value, low=42):
        return (f"pid_{pid}_luid_0x00000000_0x{low:08X}_phys_0_eng_{index}_engtype_{kind}", value)
    rows = [row(40, 1, "3D", 30), row(41, 1, "3D", 31),
            row(999, 1, "3D", 38), row(999, 2, "VideoEncode", 99),
            row(42, 3, "Compute", 20), row(43, 0, "Compute", 78, 68),
            row(999, 0, "Compute", 22, 68)]
    assert activity._engine_load(rows, {999}, {(0, 68)}) == (61, 78)
    assert activity._engine_load([row(999, 1, "VideoEncode", 99)], {999}, set()) == (0, None)
    assert activity._engine_load([], {999}, set()) == (None, None)


def test_linux_npu_delta_actual_zero_and_reset():
    monitor = ActivityMonitor()
    times = [10, 11, 12, 13]
    with (patch.object(activity.sys, "platform", "linux"),
          patch.object(activity, "_idle_seconds", return_value=None),
          patch.object(activity, "_aggregate_gpu", return_value=None),
          patch.object(activity, "_own_cpu", return_value={}),
          patch.object(activity, "_cpu_clocks", return_value=(10, 2)),
          patch.object(activity.time, "monotonic", side_effect=times),
          patch.object(activity, "_linux_npu_clocks", side_effect=[{"npu": n} for n in [1, 850001, 850001, 0]])):
        for expected in (None, 85, 0, None):
            assert monitor.sample().npu_percent == expected


def test_aggregate_does_not_mistake_own_running_encode_for_external_demand():
    monitor = ActivityMonitor()
    with (patch.object(activity.sys, "platform", "darwin"),
          patch.object(activity, "_idle_seconds", return_value=None),
          patch.object(activity, "_own_cpu", return_value={}),
          patch.object(activity, "_cpu_clocks", return_value=(10, 2)),
          patch.object(activity, "_aggregate_gpu", side_effect=[6, 96, 80, 1, 86])):
        assert monitor.sample().gpu_percent == 6
        limited = monitor.sample(encoding=True)
        assert limited.gpu_percent == 6 and limited.gpu_estimated
        assert "开工前" in evaluate_activity(ActivitySample(28, 6, gpu_estimated=True)).reason
        assert monitor.sample().gpu_percent == 80
        assert monitor.sample(encoding=True).gpu_percent == 1
        assert monitor.sample(encoding=True).gpu_percent == 1

def test_macos_apple_silicon_aggregation_reads_driver_reported_percentage():
    fixture = activity.plistlib.dumps([{"PerformanceStatistics": {"Device Utilization %": 79}}])
    with (patch.object(activity.platform, "machine", return_value="arm64"),
          patch.object(activity, "_output", return_value=fixture) as command):
        assert activity._mac_gpu() == 79
    assert "AGXAccelerator" in command.call_args.args[0]
    with patch.object(activity, "_output", return_value=b""):
        assert activity._mac_gpu() is None
