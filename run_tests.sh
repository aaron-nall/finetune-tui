#!/bin/bash
# Repeated audio capture test runner
# Usage: ./run_tests.sh <bundle_id> [num_runs] [duration]

BUNDLE_ID="${1:-com.apple.Music}"
NUM_RUNS="${2:-5}"
DURATION="${3:-5}"

echo "=== FineTune Audio Capture Test ==="
echo "Bundle: $BUNDLE_ID"
echo "Runs: $NUM_RUNS"
echo "Duration: ${DURATION}s per run"
echo "Started: $(date)"
echo ""

PASSED=0
FAILED=0

for i in $(seq 1 $NUM_RUNS); do
    echo "--- Run $i/$NUM_RUNS ---"
    if python test_audio_capture.py "$BUNDLE_ID" --duration "$DURATION"; then
        ((PASSED++))
        echo "[PASS] Run $i"
    else
        ((FAILED++))
        echo "[FAIL] Run $i"
    fi
    echo ""
    sleep 1
done

echo "=== Summary ==="
echo "Passed: $PASSED"
echo "Failed: $FAILED"
echo "Success rate: $(echo "scale=1; $PASSED * 100 / $NUM_RUNS" | bc)%"
echo "Completed: $(date)"

exit $([ $FAILED -eq 0 ] && echo 0 || echo 1)
