"""説明可能な基準式と、現場入力実績に限定した保守的な補正。"""
import math
import re
import statistics

# データの少ない工程・機械に過度に追従しないための固定ハイパーパラメータ。
_MIN_PROCESS_SAMPLES = 3
_PROCESS_PRIOR_STRENGTH = 20.0
_MACHINE_PRIOR_STRENGTH = 10.0
_MIN_CORRECTION = 0.85
_MAX_CORRECTION = 1.15
_MIN_OBSERVATION_RATIO = 0.5
_MAX_OBSERVATION_RATIO = 2.0


def _valid_number(value, *, positive=False):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or (number <= 0 if positive else number < 0):
        return None
    return number


def _ratios(rows, metric):
    ratios = []
    for row in rows:
        actual = _valid_number(row.get(f"actual_{metric}"))
        baseline = _valid_number(row.get(f"raw_predicted_{metric}"), positive=True)
        if actual is None or baseline is None or (metric == "net" and actual <= 0):
            continue
        ratios.append(min(_MAX_OBSERVATION_RATIO, max(_MIN_OBSERVATION_RATIO, actual / baseline)))
    return ratios


def _median_factor(rows, metric):
    values = _ratios(rows, metric)
    return (statistics.median(values), len(values)) if values else (1.0, 0)


def calibration_for(machine_id, process, records):
    """工程全体を事前分布にし、機械別中央値を強く縮小して補正係数を返す。"""
    eligible = [row for row in (records or []) if row.get("process") == process]
    machine_rows = [row for row in eligible if str(row.get("machine_id")) == str(machine_id)]
    factors = {}
    sample_counts = {}
    for metric in ("net", "aux"):
        process_median, process_n = _median_factor(eligible, metric)
        machine_median, machine_n = _median_factor(machine_rows, metric)
        if process_n < _MIN_PROCESS_SAMPLES:
            factor = 1.0
        else:
            process_prior = 1.0 + (process_median - 1.0) * process_n / (process_n + _PROCESS_PRIOR_STRENGTH)
            machine_weight = machine_n / (machine_n + _MACHINE_PRIOR_STRENGTH)
            factor = process_prior + machine_weight * (machine_median - process_prior)
        factors[metric] = round(min(_MAX_CORRECTION, max(_MIN_CORRECTION, factor)), 4)
        sample_counts[metric] = process_n
    return factors, max(sample_counts.values(), default=0)


def estimate(order, machines, calibration_records=None):
    """機械別の参考工数を返す。現場実績の補正幅は基準値の±15%以内。"""
    qty = max(1, int(order["quantity"]))
    dims = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", order["dimensions"] or "")[:3]]
    area_factor = min(2.0, max(0.75, (sum(dims) / 400) if dims else 1.0))
    results = []
    for machine in machines:
        available = bool(machine["active"] and machine["status"] == "稼働可能")
        supported = order["process"] in [value.strip() for value in (machine["processes"] or "").split(",")]
        capacity = max(0.2, float(machine["capacity"]))
        raw_net = round(max(0.25, (qty / capacity) * 0.018 * area_factor), 2)
        raw_aux = round(float(machine["setup_minutes"]) / 60 + (0.25 if order["process"] != "印刷" else 0.15), 2)
        factors, sample_count = calibration_for(machine["id"], order["process"], calibration_records)
        net = round(max(0.25, raw_net * factors["net"]), 2)
        auxiliary = round(max(0.0, raw_aux * factors["aux"]), 2)
        confidence = (f"現場実績 {sample_count} 件・保守補正" if sample_count >= _MIN_PROCESS_SAMPLES
                      else "参考値（有効な現場実績が不足）")
        results.append({
            "machine_id": machine["id"], "machine": machine["name"],
            "net": net, "aux": auxiliary, "total": round(net + auxiliary, 2),
            "raw_net": raw_net, "raw_aux": raw_aux,
            "net_factor": factors["net"], "aux_factor": factors["aux"],
            "calibration_samples": sample_count, "confidence": confidence,
            "supported": supported, "available": available,
        })
    return sorted(results, key=lambda row: (not (row["supported"] and row["available"]), row["total"]))


def estimate_for_machine(predictions, machine_id):
    """保存済み予測から、指定機械の有効な工数を取得する。"""
    for item in predictions or []:
        try:
            matches = int(item.get("machine_id")) == int(machine_id)
            net = float(item.get("net"))
            auxiliary = float(item.get("aux"))
        except (TypeError, ValueError, AttributeError):
            continue
        if matches and item.get("supported") and net >= 0 and auxiliary >= 0:
            total = net + auxiliary
            if math.isfinite(total) and total > 0:
                return {**item, "total": total}
    return None
