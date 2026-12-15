"""One-time, read-only reconstruction of the 2026 Sleeper dynasty regular season.

Fetches official league matchup scores and player scoring for Weeks 1–14.
Does not write to Sleeper, Google Drive, or the regular refresh output.
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from dynasty_sleeper.client import SleeperClient
from dynasty_sleeper.config import DEFAULT_CONFIG

SEASON = "2026"
WEEKS = range(1, 15)
LEAGUE_ID = DEFAULT_CONFIG.league_id


def write_csv(path, rows, fields):
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def player_name(players, pid):
    info = players.get(str(pid), {})
    return (info.get("full_name") or
            " ".join(filter(None, [info.get("first_name"), info.get("last_name")])) or
            str(pid))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="season_backfill_output")
    args = parser.parse_args()
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    client = SleeperClient(timeout=60)
    league = client.league(LEAGUE_ID)
    if str(league.get("league_id")) != LEAGUE_ID or str(league.get("season")) != SEASON:
        raise ValueError("Wrong Sleeper league or season; refusing to continue.")
    if int(league.get("total_rosters", 0)) != 10:
        raise ValueError("Expected exactly ten dynasty teams.")
    positions = [p for p in league.get("roster_positions", []) if p not in ("BN", "IR", "TAXI")]
    if len(positions) != 11:
        raise ValueError("Expected 11 starting slots; inspect league rules.")
    rosters = client.rosters(LEAGUE_ID)
    users = client.users(LEAGUE_ID)
    if len(rosters) != 10 or len({int(r["roster_id"]) for r in rosters}) != 10:
        raise ValueError("Roster count or roster IDs invalid.")
    names = {str(u["user_id"]): (u.get("metadata") or {}).get("team_name") or
             u.get("display_name") or str(u["user_id"]) for u in users}
    labels = {int(r["roster_id"]): names.get(str(r.get("owner_id")), "Roster " + str(r["roster_id"]))
              for r in rosters}
    if int(10) not in labels:
        raise ValueError("RuffRyders roster 10 not present.")
    players = client.players_nfl()
    if not isinstance(players, dict) or not players:
        raise ValueError("Player reference mapping unavailable.")

    weeks_data = []
    team_weeks = []
    player_weeks = []
    anomalies = []
    for week in WEEKS:
        data = client.matchups(LEAGUE_ID, week)
        if not isinstance(data, list) or len(data) != 10:
            raise ValueError(f"Week {week}: expected exactly ten Sleeper matchup rows.")
        by_id = {}
        groups = defaultdict(list)
        for m in data:
            rid = int(m["roster_id"])
            mid = m.get("matchup_id")
            if rid in by_id or rid not in labels or mid is None:
                raise ValueError(f"Week {week}: duplicate/unknown roster or missing matchup ID.")
            by_id[rid] = m
            groups[str(mid)].append(rid)
        if set(by_id) != set(labels) or len(groups) != 5 or any(len(v) != 2 for v in groups.values()):
            raise ValueError(f"Week {week}: incomplete five-matchup slate.")
        if any(m.get("points") is None for m in data):
            raise ValueError(f"Week {week}: missing final team scores.")

        scores = {rid: round(float(m["points"]), 2) for rid, m in by_id.items()}
        sorted_scores = sorted(scores.values(), reverse=True)
        week_records = []
        for mid, pair in groups.items():
            a, b = pair
            week_records.append({"matchup_id": mid, "rosters": pair,
                                 "scores": [scores[a], scores[b]]})
        for rid, m in sorted(by_id.items()):
            opponents = [other for pair in groups.values() if rid in pair for other in pair if other != rid]
            if len(opponents) != 1:
                raise ValueError(f"Week {week}: opponent resolution failed.")
            opponent = opponents[0]
            score = scores[rid]
            opp = scores[opponent]
            starters = [str(pid) for pid in (m.get("starters") or [])]
            if len(starters) != len(positions):
                raise ValueError(f"Week {week} roster {rid}: expected {len(positions)} starters.")
            points = m.get("players_points")
            if not isinstance(points, dict):
                raise ValueError(f"Week {week} roster {rid}: player points not supplied.")
            points = {str(pid): float(value) for pid, value in points.items() if value is not None}
            missing = [pid for pid in starters if pid not in ("0", "") and pid not in points]
            if missing:
                raise ValueError(f"Week {week} roster {rid}: missing starter scoring: {missing}.")
            calculated = round(sum(points.get(pid, 0.0) for pid in starters), 2)
            if abs(calculated - score) > 0.05:
                anomalies.append({"week": week, "roster_id": rid, "issue": "starter_sum_mismatch",
                                  "official_score": score, "starter_sum": calculated})
            all_play_wins = sum(score > s for other, s in scores.items() if other != rid)
            all_play_ties = sum(score == s for other, s in scores.items() if other != rid)
            team_weeks.append({
                "week": week, "roster_id": rid, "team_name": labels[rid],
                "score": score, "opponent_roster_id": opponent, "opponent_name": labels[opponent],
                "opponent_score": opp,
                "result": "W" if score > opp else "L" if score < opp else "T",
                "all_play_w": all_play_wins,
                "all_play_l": 9 - all_play_wins - all_play_ties,
                "all_play_t": all_play_ties,
                "weekly_score_rank": 1 + sorted_scores.index(score)
            })
            starters_set = set(starters)
            for slot, pid in zip(positions, starters):
                if pid in ("0", ""):
                    continue
                player_weeks.append({
                    "week": week, "roster_id": rid, "team_name": labels[rid],
                    "player_id": pid, "player_name": player_name(players, pid),
                    "position": (players.get(pid) or {}).get("position", ""),
                    "lineup_status": "STARTER", "slot": slot, "points": round(points[pid], 2)
                })
            for pid in (str(p) for p in (m.get("players") or [])):
                if pid not in starters_set and pid in points:
                    player_weeks.append({
                        "week": week, "roster_id": rid, "team_name": labels[rid],
                        "player_id": pid, "player_name": player_name(players, pid),
                        "position": (players.get(pid) or {}).get("position", ""),
                        "lineup_status": "BENCH", "slot": "BN", "points": round(points[pid], 2)
                    })
        weeks_data.append({"week": week, "matchups": week_records})

    if len(team_weeks) != 140:
        raise ValueError("Expected 140 team-week results.")
    by_team = defaultdict(list)
    for r in team_weeks:
        by_team[r["roster_id"]].append(r)
    summaries = []
    for rid in sorted(labels):
        entries = by_team[rid]
        if len(entries) != 14:
            raise ValueError(f"Roster {rid}: not all fourteen weeks present.")
        summaries.append({
            "roster_id": rid, "team_name": labels[rid],
            "wins": sum(r["result"] == "W" for r in entries),
            "losses": sum(r["result"] == "L" for r in entries),
            "ties": sum(r["result"] == "T" for r in entries),
            "points_for": round(sum(r["score"] for r in entries), 2),
            "points_against": round(sum(r["opponent_score"] for r in entries), 2),
            "ppg": round(sum(r["score"] for r in entries) / 14, 2),
            "all_play_w": sum(r["all_play_w"] for r in entries),
            "all_play_l": sum(r["all_play_l"] for r in entries),
            "all_play_t": sum(r["all_play_t"] for r in entries),
            "high_score": max(r["score"] for r in entries),
            "low_score": min(r["score"] for r in entries)
        })
    for roster in rosters:
        rid = int(roster["roster_id"])
        calculated = next(x for x in summaries if x["roster_id"] == rid)
        settings = roster.get("settings") or {}
        if settings.get("wins") is not None and (
            calculated["wins"] != int(settings["wins"]) or
            calculated["losses"] != int(settings.get("losses", 0))
        ):
            anomalies.append({"roster_id": rid, "issue": "standings_mismatch",
                              "computed": [calculated["wins"], calculated["losses"]],
                              "sleeper": [settings.get("wins"), settings.get("losses")]})

    write_csv(out / "team_week_results.csv", team_weeks, list(team_weeks[0]))
    write_csv(out / "player_week_results.csv", player_weeks, list(player_weeks[0]))
    write_csv(out / "season_team_summary.csv", summaries, list(summaries[0]))
    with (out / "weekly_matchup_index.json").open("w", encoding="utf-8") as f:
        json.dump(weeks_data, f, indent=2)
    report = {
        "league_id": LEAGUE_ID, "season": SEASON, "weeks": [1, 14],
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "roster_count": len(labels), "matchup_count": 70,
        "team_week_count": len(team_weeks), "player_week_count": len(player_weeks),
        "points_source": "Sleeper official league matchups and players_points; custom IDP scoring included",
        "team_names": labels, "anomalies": anomalies,
        "status": "PASS" if not anomalies else "REVIEW_REQUIRED",
        "notes": [
            "Historical player names use current Sleeper player dictionary.",
            "Historical ownership comes from week-specific matchups, not current rosters.",
            "Bench rows exist only where Sleeper returns player scoring.",
            "Official matchup points are preserved, not replaced by calculated starter totals.",
            "Independent comparison with archived Drive final snapshots remains a separate review."
        ]
    }
    (out / "validation_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"status": report["status"], "team_weeks": len(team_weeks),
                      "player_weeks": len(player_weeks), "anomalies": len(anomalies)}, indent=2))
    if anomalies:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
