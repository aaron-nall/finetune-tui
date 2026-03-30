#!/usr/bin/env python3
"""
Automated test harness for audio capture pipeline.

Usage:
  python test_audio_capture.py <bundle_id> [--duration 5] [--interval 0.2]

Example:
  python test_audio_capture.py com.apple.Music --duration 10

This script:
  1. Creates a tap for the specified app
  2. Monitors metering levels for N seconds
  3. Logs levels to stdout with timestamps
  4. Reports PASS if audio was captured, FAIL if silence
  5. Exit code: 0 = PASS, 1 = FAIL, 2 = error
"""

import argparse
import logging
import sys
import time
import threading
from dataclasses import dataclass

# Assume finetune_tui is importable from the same level
from finetune_tui.audio.process_tap import (
    ensure_tap,
    get_tap_levels,
    remove_tap,
    cleanup_all_taps,
)
from finetune_tui.audio.apps import get_app_pids_by_bundle


logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@dataclass
class TestResult:
    bundle_id: str
    duration: float
    samples_taken: int = 0
    peak_left: float = 0.0
    peak_right: float = 0.0
    avg_left: float = 0.0
    avg_right: float = 0.0
    passed: bool = False
    error: str = ""

    def __str__(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return (
            f"[{status}] {self.bundle_id} | "
            f"Peak: L={self.peak_left:.3f} R={self.peak_right:.3f} | "
            f"Avg: L={self.avg_left:.3f} R={self.avg_right:.3f} | "
            f"Samples: {self.samples_taken}/{int(self.duration * 5)}"
        )


def test_app_capture(
    bundle_id: str,
    duration: float = 5.0,
    interval: float = 0.2,
    threshold: float = 0.01,
) -> TestResult:
    """
    Test audio capture for an app.

    Args:
        bundle_id: macOS app bundle ID (e.g., 'com.apple.Music')
        duration: How long to monitor (seconds)
        interval: Polling interval (seconds)
        threshold: RMS level threshold to consider "captured audio" (0.0-1.0)

    Returns:
        TestResult with pass/fail and metrics
    """
    result = TestResult(bundle_id=bundle_id, duration=duration)

    # Find the app
    pids = get_app_pids_by_bundle(bundle_id)
    if not pids:
        result.error = f"App not running: {bundle_id}"
        logger.error(result.error)
        return result

    pid = pids[0]
    logger.info(f"Testing {bundle_id} (PID {pid})")

    # Create tap
    try:
        tap_state = ensure_tap(pid)
        if not tap_state.active:
            result.error = f"Failed to activate tap for PID {pid}"
            logger.error(result.error)
            return result
    except Exception as e:
        result.error = f"Failed to create tap: {e}"
        logger.error(result.error)
        return result

    try:
        levels_left = []
        levels_right = []
        start = time.time()
        sample_count = 0

        while time.time() - start < duration:
            try:
                left, right = get_tap_levels(pid)
                levels_left.append(left)
                levels_right.append(right)
                sample_count += 1

                # Log every 5 samples (~1 second at 0.2s interval)
                if sample_count % 5 == 0:
                    elapsed = time.time() - start
                    print(
                        f"  {elapsed:5.1f}s: L={left:.4f} R={right:.4f}",
                        file=sys.stdout,
                    )

            except Exception as e:
                logger.debug(f"Error reading levels: {e}")

            time.sleep(interval)

        result.samples_taken = sample_count

        if levels_left:
            result.peak_left = max(levels_left)
            result.peak_right = max(levels_right)
            result.avg_left = sum(levels_left) / len(levels_left)
            result.avg_right = sum(levels_right) / len(levels_right)

        # PASS if we saw any audio above threshold
        result.passed = result.peak_left > threshold or result.peak_right > threshold

    finally:
        # Cleanup
        try:
            remove_tap(pid)
        except Exception as e:
            logger.warning(f"Failed to remove tap: {e}")

    return result


def main():
    parser = argparse.ArgumentParser(
        description="Test audio capture pipeline for a macOS app."
    )
    parser.add_argument(
        "bundle_id",
        help="macOS app bundle ID (e.g., com.apple.Music)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=5.0,
        help="Test duration in seconds (default: 5)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=0.2,
        help="Polling interval in seconds (default: 0.2)",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.01,
        help="RMS threshold to consider audio captured (default: 0.01)",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Repeat test N times (default: 1)",
    )

    args = parser.parse_args()

    passed_count = 0
    failed_count = 0

    for i in range(args.repeat):
        if args.repeat > 1:
            print(f"\n=== Run {i+1}/{args.repeat} ===")

        result = test_app_capture(
            args.bundle_id,
            duration=args.duration,
            interval=args.interval,
            threshold=args.threshold,
        )

        print(result)

        if result.error:
            print(f"  Error: {result.error}", file=sys.stderr)
            return 2

        if result.passed:
            passed_count += 1
        else:
            failed_count += 1

    if args.repeat > 1:
        print(f"\n=== Summary: {passed_count} passed, {failed_count} failed ===")

    # Stop the global output AU to prevent SIGTRAP on exit
    cleanup_all_taps()

    return 0 if failed_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
