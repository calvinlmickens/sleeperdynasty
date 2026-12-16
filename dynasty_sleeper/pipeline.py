from __future__ import annotations


import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


import pandas as pd


from .client import SleeperClient
from .config import DEFAULT_CONFIG, LeagueConfig
from .normalize import normalize_league_state, normalize_transactions
from .reconcile import reconcile_snapshot, critical_failures, reconcile_roster_delta
from .matchup import load_enrichment, build_weekly_matchup_context, build_weekly_matchup_summary, write_framework_packet, first_round_bye_rosters
from .enrichment import build_auto_player_week_context
from .waiver import build_waiver_watch
from .league_final import build_league_final


EXPECTED_LIVE_SCOREBOARD_TEAMS = 10
EXPECTED_LIVE_SCOREBOARD_MATCHUPS = 5




def merge_transaction_master(master_path: Path, current: pd.DataFrame) -> pd.DataFrame:
    if master_path.exists() and master_path.stat().st_size > 0:
        old = pd.read_csv(master_path, dtype={"transaction_id": str, "player_id": str})
        combined = pd.concat([old, current], ignore_index=True)
    else:
        combined = current.copy()
    if combined.empty:
        return combined
    keys = ["transaction_id", "action", "player_id", "roster_id", "pick_season", "pick_round", "pick_original_roster_id", "pick_owner_id"]
    return combined.drop_duplicates(subset=[k for k in keys if k in combined.columns], keep="last")




def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)




def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()




def _roster_summary(state: pd.DataFrame) -> pd.DataFrame:
    if state.empty:
        return pd.DataFrame()
    return (
        state.groupby(["league_id", "roster_id", "owner_id", "team_name", "waiver_position"], dropna=False)
        .agg(rostered_players=("sleeper_player_id", "nunique"), starters=("is_starter", "sum"), matchup_id=("matchup_id", "first"))
        .reset_index()
        .sort_values("roster_id")
    )




def _find_target_roster(summary: pd.DataFrame, target_team_name: str) -> int | None:
    if summary.empty or not target_team_name:
        return None
    exact = summary[summary["team_name"].astype(str).str.casefold() == target_team_name.casefold()]
    if len(exact) == 1:
        return int(exact.iloc[0]["roster_id"])
    return None






def _number_or_none(value: Any) -> float | None:
    if value is None or pd.isna(value):
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None




def _fantasy_positions(value: Any) -> set[str]:
    if isinstance(value, (list, tuple, set)):
        return {str(item).strip().upper() for item in value if str(item).strip()}
    if value is None or pd.isna(value):
        return set()
    return {item.strip().upper() for item in str(value).split(",") if item.strip()}


def _eligible_for_lineup_slot(player_row: pd.Series, lineup_slot: str) -> bool:
    positions = _fantasy_positions(player_row.get("fantasy_positions"))
    primary = str(player_row.get("position") or "").strip().upper()
    if primary:
        positions.add(primary)
    slot = str(lineup_slot or "").strip().upper()
    if slot == "FLEX":
        return bool(positions.intersection({"RB", "WR", "TE"}))
    return slot in positions


def _top_scoring_player(rows: pd.DataFrame) -> tuple[Any, float | None]:
    if rows.empty:
        return None, None
    eligible = rows.copy()
    eligible["_points"] = pd.to_numeric(eligible["current_player_points"], errors="coerce")
    eligible = eligible.dropna(subset=["_points"])
    if eligible.empty:
        return None, None
    top = eligible.sort_values(["_points", "player_name"], ascending=[False, True]).iloc[0]
    return top.get("player_name"), _number_or_none(top.get("_points"))


def _bench_points_left_behind(rows: pd.DataFrame) -> dict[str, Any]:
    starters = rows[rows["is_starter"] == True].copy()  # noqa: E712
    bench = rows[rows["is_starter"] == False].copy()  # noqa: E712
    if starters.empty or bench.empty:
        return {"flag": False}

    starters["_points"] = pd.to_numeric(starters["current_player_points"], errors="coerce")
    bench["_points"] = pd.to_numeric(bench["current_player_points"], errors="coerce")
    best: dict[str, Any] | None = None
    for _, bench_row in bench.dropna(subset=["_points"]).iterrows():
        for _, starter_row in starters.dropna(subset=["_points"]).iterrows():
            if not _eligible_for_lineup_slot(bench_row, str(starter_row.get("lineup_slot") or "")):
                continue
            difference = float(bench_row["_points"]) - float(starter_row["_points"])
            if difference <= 0:
                continue
            candidate = {
                "flag": True,
                "bench_player": bench_row.get("player_name"),
                "bench_points": _number_or_none(bench_row.get("_points")),
                "starter_player": starter_row.get("player_name"),
                "starter_points": _number_or_none(starter_row.get("_points")),
                "lineup_slot": starter_row.get("lineup_slot"),
                "points_difference": round(difference, 2),
            }
            if best is None or candidate["points_difference"] > best["points_difference"]:
                best = candidate
    return best or {"flag": False}


def _build_live_week_outputs(
    *,
    league: dict[str, Any],
    week: int,
    pulled_at: str,
    state: pd.DataFrame,
    matchups: list[dict[str, Any]],
    enrichment: pd.DataFrame,
    finalize_week: bool,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Build a league-wide provisional scoreboard and rostered-player live score detail."""
    team_lookup = (
        state[["roster_id", "team_name"]]
        .drop_duplicates(subset=["roster_id"])
        .set_index("roster_id")["team_name"]
        .to_dict()
        if not state.empty
        else {}
    )
    matchup_by_roster = {
        int(row["roster_id"]): row
        for row in matchups
        if row.get("roster_id") is not None
    }
    matchup_groups: dict[int, list[int]] = {}
    for roster_id, row in matchup_by_roster.items():
        if row.get("matchup_id") is None:
            continue
        matchup_groups.setdefault(int(row["matchup_id"]), []).append(roster_id)

    opponent_by_roster: dict[int, int] = {}
    for roster_ids in matchup_groups.values():
        if len(roster_ids) == 2:
            opponent_by_roster[roster_ids[0]] = roster_ids[1]
            opponent_by_roster[roster_ids[1]] = roster_ids[0]

    starter_slots = [
        str(slot)
        for slot in (league.get("roster_positions") or [])
        if str(slot).upper() not in {"BN", "IR", "TAXI"}
    ]
    projection_lookup: dict[str, float | None] = {}
    if not enrichment.empty and "sleeper_player_id" in enrichment.columns:
        projection_column = "projected_points" if "projected_points" in enrichment.columns else None
        if projection_column:
            projection_lookup = {
                str(row["sleeper_player_id"]): _number_or_none(row.get(projection_column))
                for _, row in enrichment.iterrows()
            }

    player_rows: list[dict[str, Any]] = []
    for _, row in state.iterrows():
        roster_id = int(row["roster_id"])
        matchup_row = matchup_by_roster.get(roster_id, {})
        opponent_roster_id = opponent_by_roster.get(roster_id)
        player_id = str(row["sleeper_player_id"])
        actual_points = (matchup_row.get("players_points") or {}).get(player_id)
        is_starter = bool(row.get("is_starter"))
        starter_order = _number_or_none(row.get("starter_order"))
        lineup_slot = "BN"
        if is_starter and starter_order is not None:
            starter_index = int(starter_order)
            lineup_slot = starter_slots[starter_index] if starter_index < len(starter_slots) else "STARTER"
        player_rows.append(
            {
                "season": str(league.get("season") or ""),
                "week": week,
                "matchup_id": matchup_row.get("matchup_id"),
                "team_name": team_lookup.get(roster_id),
                "roster_id": roster_id,
                "opponent_team_name": team_lookup.get(opponent_roster_id),
                "opponent_roster_id": opponent_roster_id,
                "sleeper_player_id": player_id,
                "player_name": row.get("player_name"),
                "position": row.get("position"),
                "fantasy_positions": row.get("fantasy_positions"),
                "nfl_team": row.get("nfl_team"),
                "lineup_slot": lineup_slot,
                "lineup_status": "Starter" if is_starter else "Bench",
                "is_starter": is_starter,
                "starter_order": starter_order,
                "current_player_points": _number_or_none(actual_points),
                "projected_points": projection_lookup.get(player_id),
                "status": row.get("status"),
                "injury_status": row.get("injury_status"),
                "last_refreshed_utc": pulled_at,
            }
        )
    player_scores = pd.DataFrame(player_rows)
    if not player_scores.empty:
        player_scores = player_scores.sort_values(
            ["matchup_id", "roster_id", "is_starter", "starter_order", "player_name"],
            ascending=[True, True, False, True, True],
            na_position="last",
        )

    matchup_status = "FINAL" if finalize_week else "PROVISIONAL"
    scoreboard_rows: list[dict[str, Any]] = []
    for roster_id, matchup_row in sorted(
        matchup_by_roster.items(),
        key=lambda item: (item[1].get("matchup_id") or 0, item[0]),
    ):
        opponent_roster_id = opponent_by_roster.get(roster_id)
        opponent_row = matchup_by_roster.get(opponent_roster_id, {})
        team_players = player_scores[player_scores["roster_id"] == roster_id] if not player_scores.empty else pd.DataFrame()
        top_starter, top_starter_points = _top_scoring_player(
            team_players[team_players["is_starter"] == True] if not team_players.empty else pd.DataFrame()  # noqa: E712
        )
        top_bench, top_bench_points = _top_scoring_player(
            team_players[team_players["is_starter"] == False] if not team_players.empty else pd.DataFrame()  # noqa: E712
        )
        bench_mistake = _bench_points_left_behind(team_players) if not team_players.empty else {"flag": False}
        current_points = _number_or_none(matchup_row.get("points"))
        opponent_points = _number_or_none(opponent_row.get("points"))
        scoreboard_rows.append(
            {
                "season": str(league.get("season") or ""),
                "week": week,
                "matchup_id": matchup_row.get("matchup_id"),
                "team_name": team_lookup.get(roster_id),
                "roster_id": roster_id,
                "current_points": current_points,
                "opponent_team_name": team_lookup.get(opponent_roster_id),
                "opponent_roster_id": opponent_roster_id,
                "opponent_current_points": opponent_points,
                "matchup_margin": round(current_points - opponent_points, 2) if current_points is not None and opponent_points is not None else None,
                "matchup_status": matchup_status,
                "is_live": False if finalize_week else None,
                "matchup_status_basis": "finalize_run" if finalize_week else "GAME_COMPLETION_NOT_AVAILABLE_FROM_SLEEPER_MATCHUPS",
                "remaining_players_count": None,
                "completed_players_count": None,
                "completion_counts_status": "NOT_RELIABLY_DERIVABLE_FROM_SLEEPER_MATCHUPS",
                "highest_scoring_starter": top_starter,
                "highest_scoring_starter_points": top_starter_points,
                "highest_scoring_bench_player": top_bench,
                "highest_scoring_bench_points": top_bench_points,
                "bench_outscoring_eligible_starter_flag": bool(bench_mistake.get("flag")),
                "bench_points_left_behind_flag": bool(bench_mistake.get("flag")) if finalize_week else False,
                "bench_comparison_status": "FINAL" if finalize_week else "PROVISIONAL_GAME_COMPLETION_UNKNOWN",
                "bench_player_left_out": bench_mistake.get("bench_player"),
                "bench_player_points": bench_mistake.get("bench_points"),
                "outscored_starter": bench_mistake.get("starter_player"),
                "outscored_starter_points": bench_mistake.get("starter_points"),
                "eligible_lineup_slot": bench_mistake.get("lineup_slot"),
                "bench_points_difference": bench_mistake.get("points_difference"),
                "last_refreshed_utc": pulled_at,
            }
        )
    scoreboard = pd.DataFrame(scoreboard_rows)

    errors: list[str] = []
    team_count = int(scoreboard["roster_id"].nunique()) if not scoreboard.empty else 0
    matchup_count = int(scoreboard["matchup_id"].nunique()) if not scoreboard.empty else 0
    if team_count != EXPECTED_LIVE_SCOREBOARD_TEAMS:
        errors.append(f"expected {EXPECTED_LIVE_SCOREBOARD_TEAMS} teams, found {team_count}")
    bye_rosters = first_round_bye_rosters(league, matchups, week) if not finalize_week else set()
    expected_matchups = EXPECTED_LIVE_SCOREBOARD_MATCHUPS - len(bye_rosters) // 2
    if matchup_count != expected_matchups:
        errors.append(f"expected {expected_matchups} matchups, found {matchup_count}")
    if not scoreboard.empty:
        null_rosters = set(scoreboard.loc[scoreboard["matchup_id"].isna(), "roster_id"].astype(int))
        if null_rosters != bye_rosters:
            errors.append(f"unexpected missing matchup IDs: {sorted(null_rosters - bye_rosters)}")
        paired = scoreboard[scoreboard["matchup_id"].notna()]
        invalid_matchups = paired.groupby("matchup_id")["roster_id"].nunique()
        if bye_rosters:
            mask = scoreboard["roster_id"].isin(bye_rosters)
            scoreboard.loc[mask, "matchup_status"] = "BYE"
            scoreboard.loc[mask, "matchup_status_basis"] = "VERIFIED_FIRST_ROUND_PLAYOFF_BYE"
            player_scores.loc[player_scores["roster_id"].isin(bye_rosters), "opponent_roster_id"] = None
        invalid_matchups = invalid_matchups[invalid_matchups != 2]
        if not invalid_matchups.empty:
            errors.append(f"matchups without exactly two teams: {invalid_matchups.index.tolist()}")
    player_team_count = int(player_scores["roster_id"].nunique()) if not player_scores.empty else 0
    if player_team_count != EXPECTED_LIVE_SCOREBOARD_TEAMS:
        errors.append(f"player detail expected {EXPECTED_LIVE_SCOREBOARD_TEAMS} teams, found {player_team_count}")

    validation = {
        "status": "PASS" if not errors else "FAIL",
        "errors": errors,
        "team_rows": int(len(scoreboard)),
        "unique_teams": team_count,
        "unique_matchups": matchup_count,
        "player_rows": int(len(player_scores)),
    }
    return scoreboard, player_scores, validation


def _build_final_week_snapshot(
    *,
    league: dict[str, Any],
    week: int,
    pulled_at: str,
    matchups: list[dict[str, Any]],
    matchup_meta: dict[str, Any],
    pregame_context_path: str | Path,
) -> dict[str, Any]:
    """Join final Sleeper scoring to the last pregame lineup/projection context."""
    pregame_path = Path(pregame_context_path)
    if not pregame_path.exists() or pregame_path.stat().st_size == 0:
        raise RuntimeError(f"Pregame matchup context not found: {pregame_path}")


    context = pd.read_csv(pregame_path, dtype={"sleeper_player_id": str})
    if context.empty:
        raise RuntimeError("Pregame matchup context is empty")
    context_week = pd.to_numeric(context.get("week"), errors="coerce").dropna().astype(int).unique().tolist()
    if context_week != [week]:
        raise RuntimeError(f"Pregame context week mismatch: expected {week}, found {context_week}")


    target_roster_id = int(matchup_meta["target_roster_id"])
    opponent_roster_id = int(matchup_meta["opponent_roster_id"])
    matchup_by_roster = {
        int(row["roster_id"]): row
        for row in matchups
        if row.get("roster_id") is not None
    }
    missing = [rid for rid in (target_roster_id, opponent_roster_id) if rid not in matchup_by_roster]
    if missing:
        raise RuntimeError(f"Final Sleeper matchup rows missing for roster IDs: {missing}")


    def side_payload(roster_id: int, side: str) -> dict[str, Any]:
        matchup_row = matchup_by_roster[roster_id]
        actuals = {
            str(player_id): _number_or_none(points)
            for player_id, points in (matchup_row.get("players_points") or {}).items()
        }
        rows = context[context["roster_id"].astype(int) == roster_id].copy()
        rows["_starter_sort"] = pd.to_numeric(rows.get("starter_order"), errors="coerce")
        rows = rows.sort_values(
            ["is_starter", "_starter_sort", "player_name"],
            ascending=[False, True, True],
            na_position="last",
        )


        players: list[dict[str, Any]] = []
        for _, row in rows.iterrows():
            player_id = str(row["sleeper_player_id"])
            players.append(
                {
                    "sleeper_player_id": player_id,
                    "player_name": row.get("player_name"),
                    "position": row.get("position"),
                    "nfl_team": row.get("nfl_team"),
                    "lineup_slot": row.get("lineup_slot"),
                    "lineup_status": row.get("lineup_status"),
                    "is_starter": bool(row.get("is_starter")),
                    "starter_order": _number_or_none(row.get("starter_order")),
                    "pregame_projected_points": _number_or_none(row.get("projected_points_numeric")),
                    "actual_fantasy_points": actuals.get(player_id),
                }
            )


        starters = [player for player in players if player["is_starter"]]
        bench = [player for player in players if not player["is_starter"]]
        starter_actual_total = round(
            sum(player["actual_fantasy_points"] or 0.0 for player in starters),
            2,
        )
        return {
            "side": side,
            "roster_id": roster_id,
            "team_name": rows["team_name"].iloc[0] if not rows.empty else None,
            "final_score": _number_or_none(matchup_row.get("points")),
            "starter_actual_total": starter_actual_total,
            "starters": starters,
            "bench": bench,
        }


    target = side_payload(target_roster_id, "TARGET")
    opponent = side_payload(opponent_roster_id, "OPPONENT")
    target_score = target["final_score"]
    opponent_score = opponent["final_score"]
    result = (
        "WIN" if target_score is not None and opponent_score is not None and target_score > opponent_score
        else "LOSS" if target_score is not None and opponent_score is not None and target_score < opponent_score
        else "TIE" if target_score is not None and opponent_score is not None
        else "UNKNOWN"
    )


    return {
        "schema_version": "1.0",
        "snapshot_type": "FINAL_WEEK",
        "status": "PASS",
        "captured_at_utc": pulled_at,
        "projection_source": "last_pregame_weekly_matchup_context",
        "projection_captured_at_utc": context["pulled_at_utc"].dropna().iloc[0] if context["pulled_at_utc"].notna().any() else None,
        "season": str(league.get("season") or ""),
        "week": week,
        "league_id": str(league.get("league_id") or ""),
        "matchup_id": matchup_meta.get("matchup_id"),
        "result": result,
        "final_score": {
            "target": target_score,
            "opponent": opponent_score,
            "target_minus_opponent": round(target_score - opponent_score, 2) if target_score is not None and opponent_score is not None else None,
        },
        "target": target,
        "opponent": opponent,
    }




def run_refresh(
    week: int,
    output_dir: str | Path = "output",
    config: LeagueConfig = DEFAULT_CONFIG,
    fixture_dir: str | Path | None = None,
    pull_players: bool = True,
    previous_state: str | Path | None = None,
    enrichment_file: str | Path | None = None,
    finalize_week: bool = False,
    pregame_context: str | Path | None = None,
) -> dict[str, Path | list[str] | int | None]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = output_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    client = SleeperClient(fixture_dir=fixture_dir)
    pulled_at = datetime.now(timezone.utc).isoformat()


    league = client.league(config.league_id)
    users = client.users(config.league_id)
    rosters = client.rosters(config.league_id)
    matchups = client.matchups(config.league_id, week)
    traded_picks = client.traded_picks(config.league_id)
    players = client.players_nfl() if pull_players else {}


    projection_payload: Any = {}
    projection_fetch_status = "NOT_ATTEMPTED"
    projection_fetch_error: str | None = None
    if enrichment_file is None:
        try:
            projection_payload = client.weekly_projections(league.get("season") or 2026, week)
            projection_fetch_status = "PASS"
        except Exception as exc:
            # Projection availability must never invalidate otherwise trusted league state.
            projection_fetch_status = "FAIL_NONFATAL"
            projection_fetch_error = str(exc)


    # Pull season-to-date transaction rounds so a baseline snapshot can be reconciled
    # against any completed move observed in current ownership.
    tx_by_week: dict[int, list[dict[str, Any]]] = {}
    for tx_week in range(1, week + 1):
        tx_by_week[tx_week] = client.transactions(config.league_id, tx_week)


    _write_json(raw_dir / "league.json", league)
    _write_json(raw_dir / "users.json", users)
    _write_json(raw_dir / "rosters.json", rosters)
    _write_json(raw_dir / f"matchups_week_{week}.json", matchups)
    _write_json(raw_dir / "traded_picks.json", traded_picks)
    _write_json(raw_dir / "players_nfl.json", players)
    if enrichment_file is None:
        _write_json(raw_dir / f"projections_week_{week}.json", projection_payload)
    for tx_week, payload in tx_by_week.items():
        _write_json(raw_dir / f"transactions_week_{tx_week}.json", payload)


    state = normalize_league_state(league, users, rosters, players, matchups, week)
    tx_frames = [normalize_transactions(payload) for payload in tx_by_week.values()]
    tx_current = pd.concat(tx_frames, ignore_index=True) if tx_frames else pd.DataFrame()
    report = reconcile_snapshot(league, rosters, state, config, matchups)
    failures = critical_failures(report)
    summary = _roster_summary(state)
    target_roster_id = _find_target_roster(summary, config.target_team_name)


    state_path = output_dir / "league_state_current.csv"
    summary_path = output_dir / "roster_summary_current.csv"
    tx_current_path = output_dir / "league_transactions_current.csv"
    tx_master_path = output_dir / "league_transactions_master.csv"
    report_path = output_dir / "reconciliation_report.csv"
    picks_path = output_dir / "traded_picks_current.csv"
    delta_path = output_dir / "roster_delta_reconciliation.csv"
    manifest_path = output_dir / "manifest.json"
    matchup_context_path = output_dir / "weekly_matchup_context.csv"
    matchup_summary_path = output_dir / "weekly_matchup_summary.csv"
    framework_packet_path = output_dir / "framework_matchup_packet.md"
    player_week_context_path = output_dir / "player_week_context.csv"
    live_scoreboard_path = output_dir / "league_live_scoreboard.csv"
    live_player_scores_path = output_dir / "league_live_player_scores.csv"
    final_snapshot_path = output_dir / f"week_{week}_final_snapshot.json" if finalize_week else None
    league_final_path = output_dir / f"week_{week}_league_final_snapshot.json" if finalize_week else None


    state.to_csv(state_path, index=False)
    summary.to_csv(summary_path, index=False)
    tx_current.to_csv(tx_current_path, index=False)
    master = merge_transaction_master(tx_master_path, tx_current)
    master.to_csv(tx_master_path, index=False)
    report.to_csv(report_path, index=False)
    picks_df = pd.DataFrame(traded_picks)
    if picks_df.empty:
        picks_df = pd.DataFrame(columns=["season", "round", "roster_id", "previous_owner_id", "owner_id"])
    picks_df.to_csv(picks_path, index=False)


    baseline_status = "ESTABLISHED_THIS_RUN"
    delta_failures: list[str] = []
    if previous_state:
        previous_path = Path(previous_state)
        if previous_path.exists() and previous_path.stat().st_size > 0:
            previous = pd.read_csv(previous_path, dtype={"sleeper_player_id": str})
            delta_report = reconcile_roster_delta(previous, state, tx_current)
            baseline_status = "COMPARED_TO_PREVIOUS"
            if not delta_report.empty:
                delta_failures = delta_report.loc[delta_report["status"] == "FAIL", "sleeper_player_id"].astype(str).tolist()
        else:
            delta_report = pd.DataFrame([{"status": "BASELINE", "detail": "previous state path not found; current snapshot establishes baseline"}])
    else:
        delta_report = pd.DataFrame([{"status": "BASELINE", "detail": "no previous state supplied; current snapshot establishes baseline"}])
    delta_report.to_csv(delta_path, index=False)


    if enrichment_file:
        enrichment, enrichment_status = load_enrichment(enrichment_file, week)
        enrichment_meta = {"status": enrichment_status, "source": "provided_enrichment_file"}
    else:
        enrichment, enrichment_meta = build_auto_player_week_context(league, players, projection_payload, week)
        enrichment_status = "AUTO_LOADED" if enrichment_meta.get("status") == "LOADED" else str(enrichment_meta.get("status"))
    enrichment.to_csv(player_week_context_path, index=False)

    waiver_watch_path = output_dir / "waiver_watch_v2.csv"
    waiver_summary_path = output_dir / "waiver_watch_summary_v2.csv"
    waiver_projection_source = "Sleeper weekly projections endpoint (api.sleeper.com)"
    waiver_projection_payload = projection_payload
    if enrichment_file and not enrichment.empty:
        waiver_projection_source = "validated weekly enrichment input"
        # Reuse the already validated weekly enrichment input when supplied; do
        # not silently discard its current projection rows in waiver ranking.
        waiver_projection_payload = [
            {
                "player_id": str(row.get("sleeper_player_id")),
                "projected_points": row.get("projected_points"),
                "source_name": row.get("source_name"),
                "source_timestamp_utc": row.get("source_timestamp_utc"),
            }
            for row in enrichment.to_dict(orient="records")
        ]
    waiver_watch, waiver_summary, waiver_meta = build_waiver_watch(
        league=league,
        week=week,
        league_id=config.league_id,
        rosters=rosters,
        players=players,
        projection_payload=waiver_projection_payload,
        target_roster_id=target_roster_id,
        pulled_at=pulled_at,
        projection_source=waiver_projection_source,
    )
    waiver_watch.to_csv(waiver_watch_path, index=False)
    waiver_summary.to_csv(waiver_summary_path, index=False)


    live_scoreboard, live_player_scores, live_scoreboard_validation = _build_live_week_outputs(
        league=league,
        week=week,
        pulled_at=pulled_at,
        state=state,
        matchups=matchups,
        enrichment=enrichment,
        finalize_week=finalize_week,
    )
    live_scoreboard.to_csv(live_scoreboard_path, index=False)
    live_player_scores.to_csv(live_player_scores_path, index=False)


    bye_rosters = first_round_bye_rosters(league, matchups, week) if not finalize_week else set()
    matchup_context, matchup_meta = build_weekly_matchup_context(league, state, target_roster_id, week, enrichment, bye_rosters) if target_roster_id is not None else (pd.DataFrame(), {"status": "FAIL", "reason": "target_roster_unresolved"})
    matchup_context.to_csv(matchup_context_path, index=False)
    matchup_summary = build_weekly_matchup_summary(matchup_context, matchup_meta, enrichment_status)
    matchup_summary.to_csv(matchup_summary_path, index=False)
    write_framework_packet(framework_packet_path, matchup_context, matchup_summary)


    if finalize_week:
        if matchup_meta.get("status") != "PASS":
            raise RuntimeError("Cannot finalize week because matchup derivation did not pass")
        if pregame_context is None:
            raise RuntimeError("--pregame-context is required when --finalize-week is used")
        final_snapshot = _build_final_week_snapshot(
            league=league,
            week=week,
            pulled_at=pulled_at,
            matchups=matchups,
            matchup_meta=matchup_meta,
            pregame_context_path=pregame_context,
        )
        _write_json(final_snapshot_path, final_snapshot)
        league_final = build_league_final(
            league, week, matchups, state, pulled_at,
            team_count=config.expected_teams,
        )
        _write_json(league_final_path, league_final)


    overall_status = (
        "PASS"
        if not failures
        and not delta_failures
        and (matchup_meta.get("status") == "PASS" or (not finalize_week and matchup_meta.get("status") == "BYE"))
        and live_scoreboard_validation["status"] == "PASS"
        and waiver_meta["status"] == "PASS"
        else "FAIL"
    )
    manifest = {
        "schema_version": "0.8",
        "generated_at_utc": pulled_at,
        "overall_status": overall_status,
        "league_id": config.league_id,
        "league_name_expected": config.league_name,
        "league_name_resolved": league.get("name"),
        "season": league.get("season"),
        "week": week,
        "target_team_name": config.target_team_name,
        "target_roster_id": target_roster_id,
        "target_roster_resolution": "PASS" if target_roster_id is not None else "REVIEW_REQUIRED",
        "baseline_status": baseline_status,
        "counts": {
            "users": len(users),
            "rosters": len(rosters),
            "rostered_player_rows": int(len(state)),
            "unique_rostered_players": int(state["sleeper_player_id"].nunique()) if not state.empty else 0,
            "matchup_rows": len(matchups),
            "transaction_action_rows": int(len(tx_current)),
            "traded_picks": len(traded_picks),
            "player_dictionary": len(players),
            "live_scoreboard_team_rows": live_scoreboard_validation["team_rows"],
            "live_scoreboard_unique_teams": live_scoreboard_validation["unique_teams"],
            "live_scoreboard_unique_matchups": live_scoreboard_validation["unique_matchups"],
            "live_player_score_rows": live_scoreboard_validation["player_rows"],
        },
        "critical_reconciliation_failures": failures,
        "unreconciled_roster_delta_player_ids": delta_failures,
        "matchup_derivation_status": matchup_meta.get("status"),
        "playoff_bye_roster_ids": sorted(bye_rosters),
        "opponent_roster_id": matchup_meta.get("opponent_roster_id"),
        "opponent_team_name": matchup_meta.get("opponent_team_name"),
        "external_enrichment_status": enrichment_status,
        "projection_fetch_status": projection_fetch_status,
        "projection_fetch_error": projection_fetch_error,
        "projection_enrichment_meta": enrichment_meta,
        "waiver_watch": {
            **waiver_meta,
            "outputs_generated": {
                "waiver_pool": waiver_meta.get("waiver_pool_generated", False),
                "waiver_watch_v2.csv": waiver_watch_path.exists(),
                "waiver_watch_summary_v2.csv": waiver_summary_path.exists(),
            },
        },
        "framework_ready": bool(matchup_summary.iloc[0].get("framework_ready", False)) if not matchup_summary.empty else False,
        "framework_gate": matchup_summary.iloc[0].get("framework_gate") if not matchup_summary.empty else "HOLD_MATCHUP_DERIVATION_FAILED",
        "live_scoreboard_status": live_scoreboard_validation["status"],
        "live_scoreboard_validation_errors": live_scoreboard_validation["errors"],
        "final_snapshot_status": "PASS" if final_snapshot_path is not None else "NOT_REQUESTED",
        "league_final_snapshot_status": "PASS" if league_final_path is not None else "NOT_REQUESTED",
        "files": {},
    }


    manifest_files = [state_path, summary_path, tx_current_path, tx_master_path, report_path, picks_path, delta_path, player_week_context_path, matchup_context_path, matchup_summary_path, framework_packet_path, live_scoreboard_path, live_player_scores_path, waiver_watch_path, waiver_summary_path]
    if final_snapshot_path is not None:
        manifest_files.append(final_snapshot_path)
        manifest_files.append(league_final_path)
    for p in manifest_files:
        manifest["files"][p.name] = {"sha256": _sha256(p), "bytes": p.stat().st_size}
    _write_json(manifest_path, manifest)


    return {
        "league_state": state_path,
        "roster_summary": summary_path,
        "transactions_current": tx_current_path,
        "transactions_master": tx_master_path,
        "traded_picks": picks_path,
        "reconciliation": report_path,
        "roster_delta_reconciliation": delta_path,
        "manifest": manifest_path,
        "weekly_matchup_context": matchup_context_path,
        "weekly_matchup_summary": matchup_summary_path,
        "framework_matchup_packet": framework_packet_path,
        "player_week_context": player_week_context_path,
        "league_live_scoreboard": live_scoreboard_path,
        "league_live_player_scores": live_player_scores_path,
        "waiver_watch": waiver_watch_path,
        "waiver_watch_summary": waiver_summary_path,
        "final_week_snapshot": final_snapshot_path,
        "league_final_snapshot": league_final_path,
        "target_roster_id": target_roster_id,
        "critical_failures": failures
        + (["UNRECONCILED_ROSTER_DELTA"] if delta_failures else [])
        + (["MATCHUP_DERIVATION_FAILED"] if matchup_meta.get("status") not in ({"PASS", "BYE"} if not finalize_week else {"PASS"}) else [])
        + (["LIVE_SCOREBOARD_VALIDATION_FAILED"] if live_scoreboard_validation["status"] != "PASS" else [])
        + (["WAIVER_WATCH_VALIDATION_FAILED"] if waiver_meta["status"] != "PASS" else []),
    }
