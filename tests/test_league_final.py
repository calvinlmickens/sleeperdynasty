import unittest
import pandas as pd
from dynasty_sleeper.league_final import build_league_final

class LeagueFinalTests(unittest.TestCase):
    def data(self):
        league={"league_id":"1402840136382742528","season":"2026","roster_positions":["QB"]*11+["BN"]}
        games=[];rows=[]
        for rid in range(1,11):
            ids=[str(rid*100+i) for i in range(11)]
            games.append({"roster_id":rid,"matchup_id":(rid+1)//2,"starters":ids,
                          "players_points":{p:2.0 for p in ids},"points":22.0})
            rows.extend({"roster_id":rid,"sleeper_player_id":p,"player_name":p,
                         "position":"QB","team_name":str(rid)} for p in ids)
        return league,games,pd.DataFrame(rows)
    def test_full_league(self):
        a,b,c=self.data()
        s=build_league_final(a,8,b,c,"now")
        self.assertEqual((s["team_count"],s["matchup_count"]),(10,5))
    def test_incomplete_fails(self):
        a,b,c=self.data()
        with self.assertRaises(RuntimeError):
            build_league_final(a,8,b[:-1],c,"now")
    def test_score_mismatch_fails(self):
        a,b,c=self.data()
        b[0]["points"]=99
        with self.assertRaises(RuntimeError):
            build_league_final(a,8,b,c,"now")


class PlayoffByeRefreshTests(unittest.TestCase):
    def data(self):
        league = {
            "league_id": "1402840136382742528", "season": "2026",
            "roster_positions": ["QB", "BN"],
            "settings": {"playoff_week_start": 15, "playoff_teams": 6, "num_teams": 10},
        }
        matchups, rows = [], []
        for rid, mid in enumerate([None, 4, 5, 1, 5, 1, 2, 2, 4, None], 1):
            pid = str(rid * 100)
            matchups.append({"roster_id": rid, "matchup_id": mid, "players": [pid],
                             "starters": [pid], "points": 0, "players_points": {pid: 0}})
            rows.append({"roster_id": rid, "matchup_id": mid, "sleeper_player_id": pid,
                         "team_name": str(rid), "player_name": pid, "position": "QB",
                         "is_starter": True, "starter_order": 0, "season": "2026",
                         "league_id": league["league_id"], "week": 15,
                         "injury_status": None, "matchup_points": 0,
                         "roster_assignment_source": "WEEKLY_MATCHUP_PLAYERS",
                         "starter_assignment_source": "WEEKLY_MATCHUP_STARTERS"})
        return league, matchups, pd.DataFrame(rows)

    def test_verified_bye_preserves_target_context_and_closes_gate(self):
        from dynasty_sleeper.matchup import (first_round_bye_rosters,
            build_weekly_matchup_context, build_weekly_matchup_summary, write_framework_packet)
        from tempfile import TemporaryDirectory
        from pathlib import Path
        league, matchups, state = self.data()
        byes = first_round_bye_rosters(league, matchups, 15)
        self.assertEqual(byes, {1, 10})
        context, meta = build_weekly_matchup_context(league, state, 10, 15, bye_roster_ids=byes)
        self.assertEqual(meta["status"], "BYE")
        self.assertIsNone(meta["opponent_roster_id"])
        self.assertEqual(set(context["roster_id"]), {10})
        summary = build_weekly_matchup_summary(context, meta, "NOT_CONFIGURED")
        self.assertEqual(summary.iloc[0]["framework_gate"], "HOLD_PLAYOFF_BYE")
        self.assertFalse(summary.iloc[0]["framework_ready"])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "packet.md"
            write_framework_packet(path, context, summary)
            self.assertIn("PLAYOFF BYE", path.read_text())
            self.assertIn("no opponent assigned", path.read_text())

    def test_missing_or_invalid_pair_remains_failure_and_writes_diagnostic(self):
        from dynasty_sleeper.matchup import (first_round_bye_rosters,
            build_weekly_matchup_context, build_weekly_matchup_summary, write_framework_packet)
        from tempfile import TemporaryDirectory
        from pathlib import Path
        league, matchups, state = self.data()
        self.assertEqual(first_round_bye_rosters(league, matchups, 14), set())
        self.assertEqual(first_round_bye_rosters(league, matchups[:-1], 15), set())
        broken = [dict(m) for m in matchups]
        broken[0].pop("matchup_id")
        self.assertEqual(first_round_bye_rosters(league, broken, 15), set())
        broken = [dict(m) for m in matchups]
        broken[1]["matchup_id"] = 99
        self.assertEqual(first_round_bye_rosters(league, broken, 15), set())
        context, meta = build_weekly_matchup_context(league, state, 10, 15)
        self.assertEqual(meta["status"], "FAIL")
        summary = build_weekly_matchup_summary(context, meta, "NOT_CONFIGURED")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "packet.md"
            write_framework_packet(path, context, summary)
            self.assertIn("HOLD_MATCHUP_DERIVATION_FAILED", path.read_text())

    def test_paired_team_unchanged(self):
        from dynasty_sleeper.matchup import first_round_bye_rosters, build_weekly_matchup_context
        league, matchups, state = self.data()
        context, meta = build_weekly_matchup_context(
            league, state, 2, 15, bye_roster_ids=first_round_bye_rosters(league, matchups, 15))
        self.assertEqual(meta["status"], "PASS")
        self.assertEqual(meta["opponent_roster_id"], 9)
        self.assertEqual(set(context["roster_id"]), {2, 9})

    def test_scoreboard_allows_only_verified_live_byes(self):
        from dynasty_sleeper.pipeline import _build_live_week_outputs
        league, matchups, state = self.data()
        kwargs = dict(league=league, pulled_at="now", state=state, matchups=matchups,
                      enrichment=pd.DataFrame(), finalize_week=False)
        board, _, validation = _build_live_week_outputs(week=15, **kwargs)
        self.assertEqual(validation["status"], "PASS", validation)
        self.assertEqual(set(board.loc[board["matchup_status"] == "BYE", "roster_id"]), {1, 10})
        self.assertEqual(validation["unique_matchups"], 4)
        _, _, invalid = _build_live_week_outputs(week=14, **kwargs)
        self.assertEqual(invalid["status"], "FAIL")
        kwargs["finalize_week"] = True
        _, _, invalid = _build_live_week_outputs(week=15, **kwargs)
        self.assertEqual(invalid["status"], "FAIL")
