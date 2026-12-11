"""Risk observations are not proof of safety."""
from math import isfinite

UNKNOWN_TRAP_LEVEL = "⚪ 证据不足 · 未评分"


def trap_assessment(data: dict) -> tuple[float | None, str]:
    score = data.get("trap_score")
    if (isinstance(score, bool) or not isinstance(score, (int, float))
            or not 1 <= score <= 10 or not isfinite(score)):
        return None, UNKNOWN_TRAP_LEVEL
    hits = data.get("signals_hit_count", 0)
    if type(hits) is not int or not 0 <= hits <= 8:
        return None, UNKNOWN_TRAP_LEVEL
    # Older reports may contain a real negative finding but cannot certify a clean scan.
    if hits > 0 and score < 9:
        level = "🔴 高度可疑" if score <= 2 else "🟠 警惕" if score <= 5 else "🟡 注意"
        return score, level
    if (hits == 0 and data.get("search_status") == "complete"
            and data.get("signals_with_samples") == 8
            and type(data.get("usable_sample_count")) is int
            and data["usable_sample_count"] >= 8):
        return score, "🟢 样本中未见明显推广"
    return None, UNKNOWN_TRAP_LEVEL
