#!/usr/bin/env python3
"""Automated unit tests for SampleRingBuffer — no audio hardware needed."""

import ctypes
import math
import sys

from finetune_tui.audio.process_tap import SampleRingBuffer


def _make_float_array(values: list[float]) -> ctypes.Array:
    arr = (ctypes.c_float * len(values))()
    for i, v in enumerate(values):
        arr[i] = v
    return arr


def _make_zero_array(n: int) -> ctypes.Array:
    return (ctypes.c_float * n)()


def test_basic_write_read():
    ring = SampleRingBuffer()
    left = _make_float_array([0.1, 0.2, 0.3, 0.4])
    right = _make_float_array([0.5, 0.6, 0.7, 0.8])
    ring.write(left, right, 4)

    assert ring.available == 4, f"Expected 4 available, got {ring.available}"

    out_l = _make_zero_array(4)
    out_r = _make_zero_array(4)
    frames, rms_l, rms_r = ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 4, 1.0,
    )
    assert frames == 4, f"Expected 4 frames read, got {frames}"
    assert abs(out_l[0] - 0.1) < 1e-5
    assert abs(out_r[2] - 0.7) < 1e-5
    assert rms_l > 0 and rms_r > 0
    assert ring.available == 0
    print("  PASS basic_write_read")


def test_volume_scaling():
    ring = SampleRingBuffer()
    left = _make_float_array([1.0, 1.0])
    right = _make_float_array([1.0, 1.0])
    ring.write(left, right, 2)

    out_l = _make_zero_array(2)
    out_r = _make_zero_array(2)
    ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 2, 0.5,
    )
    assert abs(out_l[0] - 0.5) < 1e-5, f"Expected 0.5, got {out_l[0]}"
    assert abs(out_r[1] - 0.5) < 1e-5
    print("  PASS volume_scaling")


def test_additive_mixing():
    ring = SampleRingBuffer()
    left = _make_float_array([0.3])
    right = _make_float_array([0.4])
    ring.write(left, right, 1)

    # Pre-fill output with existing audio
    out_l = _make_float_array([0.2])
    out_r = _make_float_array([0.1])
    ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 1, 1.0,
    )
    assert abs(out_l[0] - 0.5) < 1e-5, f"Expected 0.5, got {out_l[0]}"
    assert abs(out_r[0] - 0.5) < 1e-5, f"Expected 0.5, got {out_r[0]}"
    print("  PASS additive_mixing")


def test_partial_read():
    ring = SampleRingBuffer()
    left = _make_float_array([0.1, 0.2])
    right = _make_float_array([0.3, 0.4])
    ring.write(left, right, 2)

    out_l = _make_zero_array(8)
    out_r = _make_zero_array(8)
    frames, _, _ = ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 8, 1.0,
    )
    assert frames == 2, f"Expected 2, got {frames}"
    print("  PASS partial_read")


def test_empty_read():
    ring = SampleRingBuffer()
    out_l = _make_zero_array(4)
    out_r = _make_zero_array(4)
    frames, rms_l, rms_r = ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 4, 1.0,
    )
    assert frames == 0
    assert rms_l == 0.0 and rms_r == 0.0
    print("  PASS empty_read")


def test_wraparound():
    ring = SampleRingBuffer()
    cap = ring.CAPACITY
    # Fill most of the buffer
    chunk = _make_float_array([0.5] * (cap - 2))
    ring.write(chunk, chunk, cap - 2)
    # Read it all out
    out_l = _make_zero_array(cap)
    out_r = _make_zero_array(cap)
    ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), cap, 1.0,
    )
    # Now write 8 frames that will wrap around the boundary
    left = _make_float_array([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8])
    right = _make_float_array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2])
    ring.write(left, right, 8)

    out_l = _make_zero_array(8)
    out_r = _make_zero_array(8)
    frames, _, _ = ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), 8, 1.0,
    )
    assert frames == 8, f"Expected 8, got {frames}"
    assert abs(out_l[0] - 0.1) < 1e-5
    assert abs(out_l[7] - 0.8) < 1e-5
    assert abs(out_r[0] - 0.9) < 1e-5
    print("  PASS wraparound")


def test_overflow_drops_oldest():
    ring = SampleRingBuffer()
    cap = ring.CAPACITY
    # Overfill: write cap + 4 frames without reading
    big = _make_float_array([0.1] * cap)
    ring.write(big, big, cap)
    extra = _make_float_array([0.9, 0.8, 0.7, 0.6])
    ring.write(extra, extra, 4)

    assert ring.available == cap, f"Expected {cap}, got {ring.available}"

    # The oldest data should have been dropped; newest 4 frames should be 0.9..
    # Read all
    out_l = _make_zero_array(cap)
    out_r = _make_zero_array(cap)
    frames, _, _ = ring.read_mix_into(
        ctypes.addressof(out_l), ctypes.addressof(out_r), cap, 1.0,
    )
    assert frames == cap
    # Last 4 should be the extra values
    assert abs(out_l[cap - 4] - 0.9) < 1e-5
    assert abs(out_l[cap - 1] - 0.6) < 1e-5
    print("  PASS overflow_drops_oldest")


def test_multiple_write_read_cycles():
    ring = SampleRingBuffer()
    for cycle in range(100):
        n = 64
        left = _make_float_array([0.01 * (cycle % 10)] * n)
        right = _make_float_array([0.02 * (cycle % 10)] * n)
        ring.write(left, right, n)

        out_l = _make_zero_array(n)
        out_r = _make_zero_array(n)
        frames, _, _ = ring.read_mix_into(
            ctypes.addressof(out_l), ctypes.addressof(out_r), n, 1.0,
        )
        assert frames == n, f"Cycle {cycle}: expected {n}, got {frames}"
    assert ring.available == 0
    print("  PASS multiple_write_read_cycles")


def main():
    tests = [
        test_basic_write_read,
        test_volume_scaling,
        test_additive_mixing,
        test_partial_read,
        test_empty_read,
        test_wraparound,
        test_overflow_drops_oldest,
        test_multiple_write_read_cycles,
    ]
    print(f"Running {len(tests)} ring buffer tests...")
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
