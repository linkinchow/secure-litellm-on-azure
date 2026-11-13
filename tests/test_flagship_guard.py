import unittest

from LiteLLM.runtime import flagship_guard as g

GLOBAL = {"flagship_guard": {"models": ["gpt-6-astra", "gpt-6-sol"], "threshold_percent": 80, "suggest_models": ["gpt-6-luna"]}}
FLAGSHIP = "gpt-6-astra"


def blocked(global_metadata, teams, user, spend, budget, model=FLAGSHIP):
    return g.decide(g.resolve(global_metadata, teams, user), model, spend, budget, "2026-12-01").block


def guard(**fields):
    return {"flagship_guard": fields}


class SwitchTests(unittest.TestCase):
    def test_nothing_written_follows_global(self):
        self.assertTrue(blocked(GLOBAL, {}, {}, 2400, 3000))
        self.assertFalse(blocked(GLOBAL, {}, {}, 2399, 3000))

    def test_global_off_disables_everyone_even_with_own_thresholds(self):
        off = {"flagship_guard": {**GLOBAL["flagship_guard"], "enabled": False}}
        self.assertFalse(blocked(off, {"A": guard(threshold_usd=1)}, guard(threshold_usd=1), 2900, 3000))

    def test_team_off_and_user_off(self):
        self.assertFalse(blocked(GLOBAL, {"总裁办": guard(enabled=False)}, {}, 2900, 3000))
        self.assertFalse(blocked(GLOBAL, {}, guard(enabled=False), 2900, 3000))

    def test_team_level_is_off_only_when_every_team_is_off(self):
        self.assertTrue(blocked(GLOBAL, {"A": guard(enabled=False), "B": {}}, {}, 2900, 3000))
        self.assertFalse(blocked(GLOBAL, {"A": guard(enabled=False), "B": guard(enabled=False)}, {}, 2900, 3000))

    def test_user_off_wins_over_teams_that_are_on(self):
        self.assertFalse(blocked(GLOBAL, {"A": guard(threshold_percent=10)}, guard(enabled=False), 2900, 3000))

    def test_enabled_true_never_overrides_an_off_level(self):
        self.assertFalse(blocked(GLOBAL, {"A": guard(enabled=False)}, guard(enabled=True), 2900, 3000))

    def test_empty_metadata_is_not_off(self):
        self.assertTrue(blocked(GLOBAL, {"A": {}}, {}, 2900, 3000))


class ValueTests(unittest.TestCase):
    def test_nearest_level_thresholds_as_one_group(self):
        teams = {"研发中心": guard(threshold_percent=90)}
        self.assertFalse(blocked(GLOBAL, teams, {}, 2600, 3000))
        self.assertTrue(blocked(GLOBAL, teams, {}, 2700, 3000))
        # The user's amount replaces the team's percent entirely.
        self.assertFalse(blocked(GLOBAL, teams, guard(threshold_usd=5000), 4000, 10000))
        self.assertTrue(blocked(GLOBAL, teams, guard(threshold_usd=5000), 5000, 10000))

    def test_percent_and_amount_first_reached_wins(self):
        user = guard(threshold_percent=90, threshold_usd=1000)
        self.assertTrue(blocked(GLOBAL, {}, user, 1000, 3000))

    def test_several_teams_take_the_lowest_threshold_and_the_union_of_lists(self):
        teams = {"A": guard(threshold_percent=90, models=["gpt-6.1-sol"]), "B": guard(threshold_percent=60)}
        policy = g.resolve(GLOBAL, teams, {})
        self.assertEqual(policy.threshold_percent, 60)
        self.assertEqual(policy.source, g.Source("team", "B"))
        self.assertEqual(policy.models, ("gpt-6.1-sol",))

    def test_models_replace_the_upper_list(self):
        self.assertFalse(blocked(GLOBAL, {"A": guard(models=["gpt-6.1-sol"])}, {}, 2900, 3000))
        self.assertTrue(blocked(GLOBAL, {"A": guard(models=["gpt-6.1-sol"])}, {}, 2900, 3000, model="gpt-6.1-sol"))

    def test_non_flagship_model_is_never_blocked(self):
        self.assertFalse(blocked(GLOBAL, {}, {}, 2999, 3000, model="gpt-6-luna"))

    def test_no_threshold_anywhere_is_not_limited(self):
        self.assertFalse(blocked({"flagship_guard": {"models": [FLAGSHIP]}}, {}, {}, 2999, 3000))

    def test_percent_without_total_budget_is_not_limited(self):
        self.assertFalse(blocked(GLOBAL, {}, {}, 2999, None))
        self.assertFalse(blocked(GLOBAL, {}, {}, 2999, 0))
        self.assertTrue(blocked(GLOBAL, {}, guard(threshold_percent=80, threshold_usd=100), 100, None))


class BadConfigurationTests(unittest.TestCase):
    def test_missing_or_malformed_global_policy_disables_the_guard(self):
        self.assertFalse(blocked(None, {}, guard(threshold_usd=1), 2900, 3000))
        self.assertFalse(blocked({"flagship_guard": "oops"}, {}, guard(threshold_usd=1), 2900, 3000))

    def test_empty_global_policy_still_limits_levels_that_set_values(self):
        self.assertTrue(blocked({}, {"A": guard(models=[FLAGSHIP], threshold_usd=10)}, {}, 20, None))
        self.assertFalse(blocked({}, {}, {}, 2900, 3000))

    def test_malformed_level_is_ignored(self):
        self.assertTrue(blocked(GLOBAL, {"A": {"flagship_guard": ["x"]}}, {"flagship_guard": 5}, 2900, 3000))

    def test_misspelt_or_mistyped_field_is_ignored_alone(self):
        user = {"flagship_guard": {"enabled": False, "threshold_precent": 50}}
        self.assertFalse(blocked(GLOBAL, {}, user, 2900, 3000))
        for bad in ({"threshold_percent": "90"}, {"threshold_percent": 0}, {"threshold_percent": float("nan")},
                    {"threshold_usd": True}, {"models": "gpt-6-astra"}, {"models": [1]}, {"enabled": "false"}):
            with self.subTest(bad=bad):
                self.assertEqual(g.level_policy({"flagship_guard": bad}), {})
        self.assertEqual(g.unknown_fields({"flagship_guard": {"enabled": "no", "threshold_precent": 50, "models": ["a"]}}),
                         ["enabled", "threshold_precent"])


class MessageTests(unittest.TestCase):
    def test_message_names_the_level_and_suggests_models(self):
        teams = {"研发中心": guard(threshold_percent=90)}
        decision = g.decide(g.resolve(GLOBAL, teams, {}), FLAGSHIP, 2760, 3000, "2026-12-01")
        self.assertTrue(decision.message.startswith("[Flagship limit] You have used 92%"))
        self.assertIn('90% limit set for team "研发中心"', decision.message)
        self.assertIn("paused until 2026-12-01", decision.message)
        self.assertIn("Please use gpt-6-luna", decision.message)
        user = g.decide(g.resolve(GLOBAL, {}, guard(threshold_usd=500)), FLAGSHIP, 600, None)
        self.assertIn("reaching the $500.00 limit set for you", user.message)
        self.assertIn("until your budget resets", user.message)
        default = g.decide(g.resolve(GLOBAL, {}, {}), FLAGSHIP, 2400, 3000, "")
        self.assertIn("80% limit (default)", default.message)

    def test_small_amounts_keep_their_digits(self):
        decision = g.decide(g.resolve(GLOBAL, {}, guard(threshold_usd=0.0001)), FLAGSHIP, 0.00032, None)
        self.assertIn("You have spent $0.00032 this period, reaching the $0.0001 limit set for you", decision.message)

    def test_suggestion_never_names_the_blocked_model(self):
        user = guard(threshold_usd=1, suggest_models=[FLAGSHIP])
        decision = g.decide(g.resolve(GLOBAL, {}, user), FLAGSHIP, 5, None)
        self.assertIn("Please use a non-flagship model", decision.message)


class ReservationTests(unittest.TestCase):
    def test_only_this_users_counter_is_subtracted(self):
        reservation = {"reserved_cost": 3.0, "entries": [
            {"counter_key": "spend:user:u1", "reserved_cost": 2.5},
            {"counter_key": "spend:key:k1", "reserved_cost": 3.0},
            {"counter_key": "spend:user:u1", "reserved_cost": "bad"}]}
        self.assertEqual(g.own_reservation(reservation, "spend:user:u1"), 2.5)
        self.assertEqual(g.own_reservation(None, "spend:user:u1"), 0.0)
        self.assertEqual(g.own_reservation({"entries": "x"}, "spend:user:u1"), 0.0)


class ResetDateTests(unittest.TestCase):
    def test_reset_date_follows_the_budget_reset_timezone(self):
        from datetime import datetime, timezone
        beijing_midnight = datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)
        self.assertEqual(g.reset_date(beijing_midnight, "Asia/Shanghai"), "2026-12-01")
        self.assertEqual(g.reset_date(beijing_midnight, None), "2026-11-30")
        self.assertEqual(g.reset_date(beijing_midnight.replace(tzinfo=None), "Asia/Shanghai"), "2026-12-01")
        utc_midnight = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.assertEqual(g.reset_date(utc_midnight, "UTC"), "2026-12-01")
        self.assertEqual(g.reset_date(utc_midnight, "Not/AZone"), "2026-12-01")
        self.assertEqual(g.reset_date(None, "Asia/Shanghai"), "")
        self.assertEqual(g.reset_date("2026-12-01", "Asia/Shanghai"), "")


if __name__ == "__main__":
    unittest.main()
