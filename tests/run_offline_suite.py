import io
import os
import subprocess
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# Офлайн-сuit не должен трогать torch/Laya worker: глушим decision-слой на уровне env
# (config читает его при импорте в каждом дочернем процессе). У laya/race свой офлайн-тест.
os.environ["LAYA_ENABLED"] = "0"

OFFLINE = [
    "tests/test_tickers.py",
    "tests/test_share_class.py",
    "tests/test_dedup_policy.py",
    "tests/test_structural_price.py",
    "tests/test_stage2_policy.py",
    "tests/test_judge_gate.py",
    "tests/test_judge_risk.py",
    "tests/test_working_commit.py",
    "tests/test_produce_phase.py",
    "tests/test_final_phase.py",
    "tests/test_lm_wait_slot.py",
    "tests/test_targets_lock.py",
    "tests/test_sweep_expired.py",
    "tests/test_roundtrip_all_targets.py",
    "tests/test_cache_name.py",
    "tests/test_prune.py",
    "tests/test_laya_decide.py",
    "tests/test_split_multi.py",
    "tests/test_extract_calibrate.py",
    "tests/test_extract_e2e_offline.py",
    "tests/test_runlog.py",
    "tests/verify_targets.py",
]

fail = 0
for t in OFFLINE:
    r = subprocess.run([sys.executable, t], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = (r.stdout or "") + (r.stderr or "")
    tail = [l for l in out.splitlines() if l.strip()][-6:]
    print("=" * 70)
    print(">>>", t, "exit", r.returncode)
    print("\n".join(tail))
    if r.returncode != 0:
        fail += 1
print("=" * 70)
print("Провалившихся скриптов:", fail)
sys.exit(1 if fail else 0)
