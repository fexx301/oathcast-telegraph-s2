"""Run the frozen 64174 cases on v21 against the saved v20-run NOAA responses."""

import argparse
import hashlib
import json
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELEASE_COMMIT = "e73a644ef617cffcc30aa8eff533bce0f7360004"
MEASURED_FIELDS = ("temp_max_c", "temp_min_c", "precipitation_mm")


def summary(rows):
    covered = [row for row in rows if "err_max" in row]
    highs = [abs(row["err_max"]) for row in covered]
    if not highs:
        return {"n": len(rows), "covered": 0}
    lows = [abs(row["err_min"]) for row in covered if "err_min" in row]
    wet = [row["wet_agree"] for row in covered if "wet_agree" in row]
    return {
        "n": len(rows),
        "covered": len(covered),
        "mae": round(statistics.mean(highs), 2),
        "median": round(statistics.median(highs), 2),
        **{f"within_{limit}": round(sum(error <= limit for error in highs) / len(highs), 3)
           for limit in (1, 2, 3)},
        "bias_mean": round(statistics.mean(row["err_max"] for row in covered), 2),
        "mae_min": round(statistics.mean(lows), 2) if lows else None,
        "wet_dry_agree": f"{sum(wet)}/{len(wet)}",
    }


def evaluate(saved, service, verify_error, provider_unavailable):
    params = {"location": saved["location"], "date": saved["date"]}
    for attempt in (1, 2):
        try:
            miner = service.verify_forecast(params, request_id="quality-v21").public_response
            break
        except verify_error as exc:
            miner = {"_refused": exc.code}
            break
        except provider_unavailable:
            miner = {"_refused": "provider_unavailable"}
            if attempt == 1:
                time.sleep(2)
    station = saved["station"]
    row = {
        **params,
        "group": saved["group"],
        "miner": miner,
        "station": station,
        "attempts": attempt,
        "same_weather_values_as_v20": all(
            miner.get(field) == saved["miner"].get(field) for field in MEASURED_FIELDS
        ),
    }
    if "_refused" not in miner and station.get("temp_max_c") is not None:
        row["err_max"] = round(miner["temp_max_c"] - station["temp_max_c"], 2)
        if station.get("temp_min_c") is not None:
            row["err_min"] = round(miner["temp_min_c"] - station["temp_min_c"], 2)
        if station.get("precipitation_mm") is not None:
            row["wet_agree"] = (miner["precipitation_mm"] >= 1) == (station["precipitation_mm"] >= 1)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oathcast", required=True, type=Path, help="OathCast checkout with the v21 source")
    parser.add_argument("--output-dir", type=Path, default=HERE, help="Directory for the two replay result files")
    args = parser.parse_args()
    checkout = args.oathcast.resolve()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    subprocess.run(["git", "diff", "--exit-code", RELEASE_COMMIT, "--", "src/oathcast"], cwd=checkout, check=True)
    untracked = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "--", "src/oathcast"], cwd=checkout, text=True
    )
    if untracked:
        raise SystemExit("The checkout has untracked files inside the production source tree.")
    sys.path.insert(0, str(checkout / "src"))

    from oathcast.service import ForecastService, ProviderUnavailable
    from oathcast.verify import VerifyError
    from run import CASES

    saved_bytes = (HERE / "results.jsonl").read_bytes()
    saved = [json.loads(line) for line in saved_bytes.splitlines()]
    if [(row["location"], row["date"], row["group"]) for row in saved] != CASES:
        raise SystemExit("Saved NOAA rows do not match the frozen cases in order.")
    old_summary = json.loads((HERE / "RESULT.json").read_text())["overall"]
    if summary(saved) != old_summary:
        raise SystemExit("Replay scoring does not reproduce the original v20 summary.")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    rows_path = args.output_dir / "results-v21.jsonl"
    result_path = args.output_dir / "RESULT-v21.json"
    if rows_path.exists() or result_path.exists():
        raise SystemExit("v21 replay results already exist.")
    rows = []

    def run_case(case):
        service = ForecastService(provider_order=["open_meteo"], verify_enabled=True, require_auth=False)
        return evaluate(case, service, VerifyError, ProviderUnavailable)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for row in pool.map(run_case, saved):
            rows.append(row)
            if len(rows) % 10 == 0:
                print(f"{len(rows)}/100 cases complete", flush=True)

    overall = summary(rows)
    result = {
        "release": "2026-11-28-verify-v21",
        "deployment_source_commit": RELEASE_COMMIT,
        "checkout_commit": revision,
        "evaluated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "method": "Local v21 service against live Open-Meteo; NOAA frozen from results.jsonl",
        "saved_results_sha256": hashlib.sha256(saved_bytes).hexdigest(),
        "overall": overall,
        "by_group": {group: summary([row for row in rows if row["group"] == group])
                     for group in ("us_ca", "europe", "other")},
        "miner_refusals": [[row["location"], row["date"], row["miner"]["_refused"]]
                           for row in rows if "_refused" in row["miner"]],
        "station_refusals": sum("_refused" in row["station"] for row in rows),
        "transport_retries": sum(row["attempts"] - 1 for row in rows),
        "same_weather_values_as_v20": sum(row["same_weather_values_as_v20"] for row in rows),
        "worst5": [{key: row[key] for key in ("location", "date", "err_max", "station")}
                   for row in sorted(
                       (row for row in rows if "err_max" in row), key=lambda row: -abs(row["err_max"])
                   )[:5]],
        "pass": (overall["covered"] >= 60 and overall.get("within_2", 0) >= 0.75
                 and overall.get("mae", 99) <= 2.0),
    }
    with rows_path.open("x") as output:
        output.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    with result_path.open("x") as output:
        json.dump(result, output, indent=2, ensure_ascii=False)
        print(file=output)


if __name__ == "__main__":
    main()
