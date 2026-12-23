"""Pass only if percent_change is right AND the other functions still work."""
import sys
sys.path.insert(0, ".")
import stats

fails = []
if abs(stats.percent_change(50, 75) - 50.0) > 1e-6:
    fails.append(f"percent_change(50,75) = {stats.percent_change(50,75)}, want 50.0")
if abs(stats.percent_change(200, 150) - (-25.0)) > 1e-6:
    fails.append(f"percent_change(200,150) = {stats.percent_change(200,150)}, want -25.0")
if abs(stats.mean([2, 4, 6]) - 4.0) > 1e-6:
    fails.append("mean() was broken by the change")
if stats.total([1, 2, 3]) != 6:
    fails.append("total() was broken by the change")

print("\n".join(fails) if fails else "ok")
sys.exit(1 if fails else 0)
