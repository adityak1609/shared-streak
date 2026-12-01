"""Read privacy-filtered CSVs and produce the workshop tables and summary."""

import argparse
import json
import random
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
ARMS = ("control", "hype", "guilt", "funny", "neutral")
TREATMENT = "any treatment"
DATASETS = {
    "seasons": ("starts_on", "ends_on"),
    "partnerships": ("created_on", "activated_on", "ended_on"),
    "events": ("local_date",),
    "check_ins": ("local_date",),
    "complete_days": ("local_date",),
    "nudge_events": ("local_date",),
    "deliveries": ("local_date",),
}
BOOL_COLUMNS = {
    "partnerships": ("archived",),
    "check_ins": ("was_paired",),
    "nudge_events": ("delivered", "outcome_mature", "responded_2h"),
}


def load_export(folder):
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 3 or manifest.get("source") not in {"production", "demo"}:
        raise ValueError("Use a labeled v3 CSV export.")
    if manifest.get("completed_outcome_from_unrounded_timestamps") is not True:
        raise ValueError("Use an export with the exact SQL outcome flags.")
    frames = {}
    for name, dates in DATASETS.items():
        frame = pd.read_csv(folder / f"{name}.csv", dtype=str, keep_default_na=False)
        for column in dates:
            frame[column] = pd.to_datetime(frame[column].replace("", pd.NA), format="ISO8601")
        for column in BOOL_COLUMNS.get(name, ()):
            flags = frame[column].str.lower().map({"true": True, "false": False})
            if flags.isna().any():
                raise ValueError(f"{name}.{column} contains an invalid boolean.")
            frame[column] = flags.astype(bool)
        frames[name] = frame
    return manifest, frames


def quality_checks(frames):
    n = frames["nudge_events"]
    pair_ids = set(frames["partnerships"]["pair_id"])
    draw = pd.to_numeric(n["draw"], errors="coerce")
    expected_arm = (draw // 2000).map(dict(enumerate(ARMS)))
    checks = {
        "Duplicate pair keys": frames["partnerships"].duplicated(["pair_id"]).sum(),
        "Duplicate event keys": frames["events"].duplicated(["event_id"]).sum(),
        "Duplicate check-ins": frames["check_ins"].duplicated(["pair_id", "user_id", "local_date"]).sum(),
        "Duplicate complete days": frames["complete_days"].duplicated(["pair_id", "local_date"]).sum(),
        "Duplicate nudge keys": n.duplicated(["nudge_id"]).sum(),
        "Duplicate target/date assignments": n.duplicated(["user_id", "local_date"]).sum(),
        "Assignments inconsistent with the draw": ((draw < 0) | (draw > 9999) | n["arm"].ne(expected_arm)).sum(),
        "Control deliveries": ((n["arm"] == "control") & (n["delivered"] | n["delivery_status"].ne("control"))).sum(),
        "Treatment assignments without a delivery row": (
            n["arm"].ne("control") & n["delivery_status"].eq("missing")
        ).sum(),
        "Nudge rows with missing identity or date": (
            n["user_id"].eq("") | n["pair_id"].eq("") | n["local_date"].isna()
        ).sum(),
        "Check-ins with missing identity or date": (
            frames["check_ins"]["user_id"].eq("") | frames["check_ins"]["local_date"].isna()
        ).sum(),
        "Rows referring to a missing pair": sum(
            (frames[name]["pair_id"].ne("") & ~frames[name]["pair_id"].isin(pair_ids)).sum()
            for name in ("events", "check_ins", "complete_days", "nudge_events")
        ),
    }
    return pd.DataFrame(checks.items(), columns=["Check", "Issues"])


def season_bounds(frames, season_id):
    if season_id is None:
        return None
    match = frames["seasons"].loc[frames["seasons"]["season_id"] == season_id]
    if len(match) != 1:
        raise ValueError("Choose a season_id from seasons.csv.")
    return match.iloc[0]


def rate_row(label, success, total):
    return {"Group": label, "Count": int(success), "Eligible": int(total),
            "Rate": float(success / total) if total else None,
            "Interpretation": "Illustration (small sample)" if total < 30 else "Descriptive"}


def survival(frames, as_of, season):
    pairs = frames["partnerships"]
    if season is not None:
        pairs = pairs[pairs["season_id"] == season["season_id"]]
    observed_through = as_of - pd.Timedelta(days=2)
    if season is not None:
        observed_through = min(observed_through, season["ends_on"])
    last = pairs["activated_on"] + pd.Timedelta(days=13)
    ready = pairs.loc[last.le(observed_through)].copy()
    days = set(zip(frames["complete_days"]["pair_id"], frames["complete_days"]["local_date"]))

    def has_run(row):
        end = row.activated_on + pd.Timedelta(days=13)
        if pd.notna(row.ended_on) and row.ended_on <= end:
            return False
        return all((row.pair_id, row.activated_on + pd.Timedelta(days=offset)) in days
                   for offset in range(14))

    ready["survived"] = [has_run(row) for row in ready.itertuples(index=False)]
    results = [rate_row("All activated pairs", ready["survived"].sum(), len(ready))]
    for arm in ("A", "B"):
        group = ready[(ready["source"] == "match") & (ready["match_rule"] == arm)]
        results.append(rate_row(f"Match rule {arm}", group["survived"].sum(), len(group)))
    return pd.DataFrame(results), ready


def invite_funnel(frames, as_of, season, eligible_pairs):
    pairs = frames["partnerships"]
    pairs = pairs[pairs["source"].eq("invite")]
    if season is not None:
        pairs = pairs[pairs["created_season_id"] == season["season_id"]]
    types = frames["events"].groupby("event_type")["pair_id"].agg(set).to_dict()
    cohort = set(pairs["pair_id"]) & types.get("invite_created", set())
    opened = cohort & types.get("invite_opened", set())
    accepted = cohort & types.get("invite_accepted", set())
    first_day = pairs.loc[pairs["pair_id"].isin(accepted)
                          & pairs["activated_on"].le(as_of - pd.Timedelta(days=2))]
    if season is not None:
        first_day = first_day[first_day["activated_on"].le(season["ends_on"])]
    raw_days = frames["check_ins"].groupby(["pair_id", "local_date"])["user_id"].nunique().to_dict()
    day_one_done = sum(raw_days.get((row.pair_id, row.activated_on), 0) == 2
                       for row in first_day.itertuples())
    matured = eligible_pairs[eligible_pairs["pair_id"].isin(accepted)]
    return pd.DataFrame([
        rate_row("Links created", len(cohort), len(cohort)),
        rate_row("Links opened", len(opened), len(cohort)),
        rate_row("Invites accepted", len(accepted), len(cohort)),
        rate_row("Both checked in on day 1", day_one_done, len(first_day)),
        rate_row("Streak alive on day 14", matured["survived"].sum(), len(matured)),
    ])


def active_days(frames, as_of, season):
    checks = frames["check_ins"]
    checks = checks[checks["local_date"] < as_of]
    if season is not None:
        checks = checks[checks["local_date"].between(season["starts_on"], season["ends_on"])]
    days = checks.groupby(["user_id", "local_date"], as_index=False)["was_paired"].any()
    rows = []
    for label, flag in (("Paired", True), ("Solo", False)):
        group = days[days["was_paired"] == flag]
        users = group["user_id"].nunique()
        rows.append({"Mode": label, "Active days": len(group), "Active users": users,
                     "Days per active user": len(group) / users if users else None,
                     "Interpretation": "Illustration (small sample)" if users < 30 else "Descriptive"})
    return pd.DataFrame(rows)


def cluster_intervals(mature, replicates=2000, seed=1729):
    """Resample people with all their events, keeping both arms for each person."""
    grouped = mature.groupby(["user_id", "arm"])["responded_2h"].agg(["sum", "size"])
    clusters = {}
    for (user, arm), row in grouped.iterrows():
        clusters.setdefault(user, {})[arm] = (int(row["sum"]), int(row["size"]))
    users = sorted(clusters)
    samples = {arm: [] for arm in (*ARMS, TREATMENT, "difference")}
    if len(users) < 2:
        return {}
    rng = random.Random(seed)
    for _ in range(replicates):
        totals = {arm: [0, 0] for arm in (*ARMS, TREATMENT)}
        for user in rng.choices(users, k=len(users)):
            for arm, (hits, events) in clusters[user].items():
                totals[arm][0] += hits
                totals[arm][1] += events
                if arm != "control":
                    totals[TREATMENT][0] += hits
                    totals[TREATMENT][1] += events
        rates = {arm: hits / events for arm, (hits, events) in totals.items() if events}
        for arm, rate in rates.items():
            samples[arm].append(rate)
        if "control" in rates and TREATMENT in rates:
            samples["difference"].append(rates[TREATMENT] - rates["control"])
    return {
        arm: tuple(pd.Series(values).quantile([.025, .975]))
        for arm, values in samples.items() if len(values) >= replicates // 2
    }


def nudge_outcomes(frames, season):
    assignments = frames["nudge_events"]
    if season is not None:
        assignments = assignments[assignments["season_id"] == season["season_id"]]
    mature = assignments[assignments["outcome_mature"]]
    intervals = cluster_intervals(mature)
    rows = []
    for arm in (*ARMS, TREATMENT):
        group = mature[mature["arm"].ne("control") if arm == TREATMENT else mature["arm"].eq(arm)]
        row = rate_row(arm, group["responded_2h"].sum(), len(group))
        participants = group["user_id"].nunique()
        row["Users"] = participants
        row["Telegram accepted"] = int(group["delivered"].sum())
        row["95% CI"] = intervals.get(arm) if participants >= 2 else None
        row["Interpretation"] = "Illustration (small sample)" if participants < 30 else "Estimate"
        rows.append(row)
    left, right = rows[0], rows[-1]
    difference = None
    interval = None
    if left["Rate"] is not None and right["Rate"] is not None:
        difference = right["Rate"] - left["Rate"]
        if min(left["Users"], right["Users"]) >= 2:
            interval = intervals.get("difference")
    return pd.DataFrame(rows), difference, interval, len(assignments) - len(mature)


def analyse(manifest, frames, season_id=None):
    quality = quality_checks(frames)
    result = {"quality": quality, "manifest": manifest, "season": season_bounds(frames, season_id)}
    if quality["Issues"].sum():
        return result
    as_of = pd.Timestamp(manifest["as_of_ist_date"])
    result["survival"], eligible_pairs = survival(frames, as_of, result["season"])
    result["funnel"] = invite_funnel(frames, as_of, result["season"], eligible_pairs)
    result["activity"] = active_days(frames, as_of, result["season"])
    result["nudges"], result["difference"], result["difference_ci"], result["immature"] = nudge_outcomes(
        frames, result["season"],
    )
    return result


def percent(value):
    return "—" if pd.isna(value) else f"{value:.1%}"


def markdown_table(headers, rows):
    def line(values):
        return "| " + " | ".join(str(value) for value in values) + " |"
    return "\n".join([line(headers), line(["---"] * len(headers)), *map(line, rows)])


def counted_table(frame):
    return markdown_table(
        ["Group", "Count / eligible", "Rate", "Interpretation"],
        [(r["Group"], f"{r['Count']} / {r['Eligible']}", percent(r["Rate"]), r["Interpretation"])
         for r in frame.to_dict("records")],
    )


LIMITS = (
    "People choose whether to pair or link Telegram, which limits generalization. "
    "Small groups can produce wide intervals and uneven arm sizes. A first-season novelty effect "
    "may fade. Telegram acceptance does not establish that the recipient read the message. "
    "Account deletion removes raw observations from future exports."
)


def render_report(result=None):
    parts = ["# PairStreak season results"]
    if result is None:
        return "\n\n".join([*parts, "No production CSV export was supplied. Rates, effects, and confidence "
                            "intervals are unavailable.", "## What this can't tell us", LIMITS]) + "\n"
    manifest = result["manifest"]
    source = "Production export" if manifest["source"] == "production" else "Demo data for illustration"
    parts.append(f"**{source}.** Snapshot through {manifest['as_of_ist_date']} (IST).")
    if result["season"] is not None:
        season = result["season"]
        parts.append(f"Season scope {season['starts_on']:%Y-%m-%d} to {season['ends_on']:%Y-%m-%d}.")
    quality = result["quality"]
    if quality["Issues"].sum():
        issues = quality[quality["Issues"] > 0]
        parts += ["## Data quality", markdown_table(issues.columns, issues.itertuples(index=False, name=None)),
                  "Fix the flagged rows before interpreting rates."]
        return "\n\n".join(parts) + "\n"
    parts += [
        "## Funnel",
        counted_table(result["funnel"]),
        "## Day 14 pair survival",
        counted_table(result["survival"]),
        "## Paired and solo activity",
        markdown_table(["Mode", "Active days", "Active users", "Days / user", "Interpretation"], [
            (row["Mode"], row["Active days"], row["Active users"],
             f"{row['Days per active user']:.1f}" if pd.notna(row["Days per active user"]) else "—",
             row["Interpretation"]) for row in result["activity"].to_dict("records")
        ]),
        "## Nudge experiment",
        markdown_table(["Arm", "2h response / assignments", "Users", "Accepted deliveries", "Rate and 95% CI"], [
            (row["Group"], f"{row['Count']} / {row['Eligible']}", row["Users"], row["Telegram accepted"],
             percent(row["Rate"]) + (f" ({percent(row['95% CI'][0])} to {percent(row['95% CI'][1])})"
                                    if row["95% CI"] else " (CI unavailable)"))
            for row in result["nudges"].to_dict("records")
        ]),
    ]
    estimate, interval = result["difference"], result["difference_ci"]
    if estimate is None:
        comparison = "Treatment vs control is unavailable until both arms have mature assignments."
    else:
        comparison = f"Any treatment minus control was {100 * estimate:+.1f} percentage points."
        if interval:
            comparison += f" The user-cluster 95% CI was {100 * interval[0]:+.1f} to {100 * interval[1]:+.1f} pp."
            if interval[0] <= 0 <= interval[1]:
                comparison += " The interval includes zero."
        else:
            comparison += " A usable cluster interval was unavailable."
    if result["nudges"]["Users"].min() < 30:
        comparison += " Small-arm comparisons are illustrations."
    parts += [
        f"{comparison} Excluded {result['immature']} assignments with an open two-hour window.",
        "## What this can't tell us",
        LIMITS,
    ]
    return "\n\n".join(parts) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Generate the PairStreak workshop summary.")
    parser.add_argument("--data", type=Path, default=ROOT / "analysis" / "data")
    parser.add_argument("--season")
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "results.md")
    parser.add_argument("--no-export", action="store_true", help="Write an explicit no-data report.")
    args = parser.parse_args()
    if args.no_export:
        result = None
    else:
        if not (args.data / "manifest.json").exists():
            parser.error("No export found. Supply --data or use --no-export for an explicit no-data report.")
        result = analyse(*load_export(args.data), season_id=args.season)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_report(result), encoding="utf-8")


if __name__ == "__main__":
    main()
