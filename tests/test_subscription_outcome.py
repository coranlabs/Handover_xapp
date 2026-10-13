# Copyright 2025-2026 coRAN LABS Private Limited
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import os
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/opt/xapp" if os.path.isdir("/opt/xapp/lib") else os.path.join(HERE, "..", "src"))

import ho_xapp
from lib.xapp_core import XappCore, FeedRecord


def bare_xapp():
    x = ho_xapp.HandoverXapp.__new__(ho_xapp.HandoverXapp)
    x.active_feeds = {}
    x.early_feed_outcomes = {}
    x.metrics_lock = threading.Lock()
    x.subscription_state = {}
    x.sub_owner = {}
    x.pending_outcomes = {}
    x.kpm_subscribed = set()
    x.feeds_lock = threading.Lock()
    x.nodes_lock = threading.Lock()
    x.node_caps = {}
    x.node_stamps = {}
    x.cell_metrics = {}
    x.ue_metrics = {}
    x.ue_plan = {"enabled": False}
    x.unsubscribed = []
    x.pending_deletes = set()
    x.close_e2_feed = lambda sid: x.unsubscribed.append(sid) or 204
    return x


def notification(sub_id, instance_id, **extra):
    inst = {"XappEventInstanceId": 1234, "E2EventInstanceId": instance_id}
    inst.update(extra)
    return json.dumps({"SubscriptionId": sub_id, "SubscriptionInstances": [inst]})


class Outcome(unittest.TestCase):
    def setUp(self):
        self.x = bare_xapp()
        self.x.kpm_subscribed.add("n1")
        self.x.subscription_state["n1"] = {"state": "pending", "subscription_id": "S1", "failures": 0}
        self.x.sub_owner["S1"] = "n1"
        w = FeedRecord()
        w.feed_id = "S1"
        self.x.active_feeds["S1"] = w

    def test_success_marks_active_and_rekeys(self):
        XappCore._on_submgr_reply(self.x, "n", "p", notification("S1", 7), "json")
        self.assertEqual(self.x.subscription_state["n1"]["state"], "active")
        self.assertIn(7, self.x.active_feeds)
        self.assertIn("n1", self.x.kpm_subscribed)

    def test_success_with_leftover_error_fields_is_success(self):
        XappCore._on_submgr_reply(
            self.x, "n", "p", notification("S1", 10, ErrorCause=" ", ErrorSource="E2Node"), "json")
        self.assertEqual(self.x.subscription_state["n1"]["state"], "active")
        self.assertIn(10, self.x.active_feeds)

    def test_instance_zero_is_failure(self):
        before = time.time()
        XappCore._on_submgr_reply(self.x, "n", "p", notification("S1", 0), "json")
        st = self.x.subscription_state["n1"]
        self.assertEqual(st["state"], "failed")
        self.assertNotIn("n1", self.x.kpm_subscribed)
        self.assertGreaterEqual(st["retry_at"], before + 29)
        self.assertNotIn("S1", self.x.active_feeds)

    def test_error_cause_is_failure_and_kept(self):
        XappCore._on_submgr_reply(
            self.x, "n", "p", notification("S1", 0, ErrorCause="RTMGR route create failure", ErrorSource="RTMGR"),
            "json")
        st = self.x.subscription_state["n1"]
        self.assertEqual(st["state"], "failed")
        self.assertEqual(st["cause"]["ErrorSource"], "RTMGR")

    def test_backoff_grows_and_caps(self):
        delays = []
        for _ in range(8):
            self.x.subscription_state["n1"].update({"state": "pending", "subscription_id": "S1"})
            self.x.kpm_subscribed.add("n1")
            t = time.time()
            self.x.on_feed_outcome("S1", 0, True, {})
            delays.append(round(self.x.subscription_state["n1"]["retry_at"] - t))
        self.assertEqual(delays[:4], [30, 60, 120, 240])
        self.assertEqual(max(delays), ho_xapp.KPM_RETRY_MAX_S)

    def test_stale_notification_ignored(self):
        self.x.subscription_state["n1"]["subscription_id"] = "S2"
        self.x.on_feed_outcome("S1", 0, True, {})
        self.assertEqual(self.x.subscription_state["n1"]["state"], "pending")


class EarlyNotification(unittest.TestCase):
    def test_xapp_level_outcome_kept_until_owner_known(self):
        x = bare_xapp()
        x.on_feed_outcome("S9", 5, False, {})
        self.assertEqual(x.pending_outcomes["S9"][:3], (5, False, {}))

    def test_base_level_rekey_applied_by_subscribe(self):
        x = bare_xapp()
        XappCore._on_submgr_reply(x, "n", "p", notification("S3", 11), "json")
        self.assertEqual(x.early_feed_outcomes, {"S3": 11})


class Lifecycle(unittest.TestCase):
    def test_evidence_is_a_dict_without_metrics(self):
        x = bare_xapp()
        evidence = x.ran_evidence("n1")
        evidence["control"] = "acknowledged"
        self.assertEqual(evidence, {"control": "acknowledged"})

    def test_evidence_includes_same_gnb_units(self):
        x = bare_xapp()
        x.node_caps = {"cucp": {"gnb": "g1", "role": "gNB"}, "du": {"gnb": "g1", "role": "gNB-DU"},
                       "other": {"gnb": "g2", "role": "gNB"}}
        now = time.time()
        x.cell_metrics = {"cucp": {"metrics": {"RRC.ConnMean": 1}, "updated_at": now},
                          "du": {"metrics": {"RRU.PrbUsedDl": 5}, "updated_at": now},
                          "other": {"metrics": {"RRC.ConnMean": 9}, "updated_at": now}}
        evidence = x.ran_evidence("cucp")
        self.assertEqual(list(evidence["same_gnb"]), ["du"])
        self.assertEqual(evidence["same_gnb"]["du"]["metrics"], {"RRU.PrbUsedDl": 5})

    def test_forget_deletes_live_subscription_at_submgr(self):
        x = bare_xapp()
        x.kpm_subscribed.add("n1")
        x.subscription_state["n1"] = {"state": "active", "subscription_id": "S1"}
        x.sub_owner["S1"] = "n1"
        x.forget_subscription("n1", "test")
        self.assertEqual(x.unsubscribed, ["S1"])
        self.assertNotIn("n1", x.subscription_state)
        self.assertNotIn("S1", x.sub_owner)

    def test_failed_delete_is_retried(self):
        x = bare_xapp()
        answers = [500, 204]
        x.close_e2_feed = lambda sid: answers.pop(0)
        x.subscription_state["n1"] = {"state": "active", "subscription_id": "S1"}
        x.forget_subscription("n1", "test")
        self.assertEqual(x.pending_deletes, {"S1"})
        self.assertTrue(x.delete_subscription("S1"))
        self.assertEqual(x.pending_deletes, set())

    def test_early_failure_leaves_no_wrapper(self):
        x = bare_xapp()
        XappCore._on_submgr_reply(x, "n", "p", notification("S5", 0), "json")
        self.assertEqual(x.early_feed_outcomes, {"S5": 0})

    def test_forget_failed_does_not_call_submgr(self):
        x = bare_xapp()
        x.subscription_state["n1"] = {"state": "failed", "subscription_id": "S1"}
        x.forget_subscription("n1", "test")
        self.assertEqual(x.unsubscribed, [])

    def test_watchdog_expires_pending_and_silent_active(self):
        x = bare_xapp()
        now = time.time()
        x.kpm_subscribed.update({"p", "a", "ok"})
        x.subscription_state = {
            "p": {"state": "pending", "subscription_id": "SP", "subscribed_at": now - 3600},
            "a": {"state": "active", "subscription_id": "SA", "active_at": now - 3600},
            "ok": {"state": "active", "subscription_id": "SO", "active_at": now - 3600},
        }
        x.cell_metrics = {"ok": {"metrics": {}, "updated_at": now}}
        x.kpm_watchdog(now)
        self.assertEqual(x.subscription_state["p"]["state"], "failed")
        self.assertEqual(x.subscription_state["a"]["state"], "failed")
        self.assertEqual(x.subscription_state["ok"]["state"], "active")
        self.assertEqual(sorted(x.unsubscribed), ["SA", "SP"])
        self.assertEqual(x.kpm_subscribed, {"ok"})


class Backoff(unittest.TestCase):
    def test_accepted_but_silent_keeps_growing_backoff(self):
        x = bare_xapp()
        x.kpm_subscribed.add("n1")
        x.subscription_state["n1"] = {"state": "pending", "subscription_id": "S1", "failures": 3}
        x.sub_owner["S1"] = "n1"
        x.on_feed_outcome("S1", 4, False, {})
        self.assertEqual(x.subscription_state["n1"]["failures"], 3)

    def test_first_indication_resets_failures(self):
        x = bare_xapp()
        x.indication_count = 0
        x.kpm_subscribed.add("n1")
        x.subscription_state["n1"] = {"state": "active", "subscription_id": "S1", "failures": 3}
        x.parse_kpm_indication = lambda msg: ({"RRC.ConnMean": 0}, 10000)
        x.kpm_indication_handler("n1", 4, None, {})
        self.assertEqual(x.subscription_state["n1"]["failures"], 0)

    def test_indication_for_forgotten_node_ignored(self):
        x = bare_xapp()
        x.indication_count = 0
        x.parse_kpm_indication = lambda msg: ({"RRC.ConnMean": 0}, 10000)
        x.kpm_indication_handler("gone", 4, None, {})
        self.assertEqual(x.cell_metrics, {})


class Json(unittest.TestCase):
    def test_non_finite_values_become_null(self):
        out = ho_xapp.finite({"a": float("nan"), "b": [1.5, float("inf")], "c": (2, "x")})
        self.assertEqual(json.dumps(out, allow_nan=False), '{"a": null, "b": [1.5, null], "c": [2, "x"]}')


class ReSetup(unittest.TestCase):
    def test_new_signature_resubscribes_even_if_another_thread_refreshed_first(self):
        x = bare_xapp()
        x.waiting_for_nodes = None
        caps = {"name": "n1", "role": "gNB", "gnb": "g", "signature": "B",
                "kpm": {"ran_function_id": 2, "report_styles": {1: ["RRC.ConnMean"]}}, "rc": None, "ccc": None}
        x.node_caps = {"n1": caps}
        x.refresh_nodes = lambda: ({"n1"}, {"n1"}, {"n1": caps})
        sent = []

        class Kpm(object):
            def bind_function_id(self, fid):
                sent.append(("func", fid))

            def start_cell_report(self, node, period, metrics, gran, cb):
                sent.append(("sub", node, tuple(metrics)))
                return "S2"

        x.load_monitor = Kpm()
        x.kpm_indication_handler = None
        x.kpm_subscribed.add("n1")
        x.subscription_state["n1"] = {"state": "active", "subscription_id": "S1", "signature": "A",
                                      "active_at": time.time()}
        x.sub_owner["S1"] = "n1"
        old = ho_xapp.KPM_SUBSCRIBE
        ho_xapp.KPM_SUBSCRIBE = True
        try:
            x.try_kpm_subscribe()
        finally:
            ho_xapp.KPM_SUBSCRIBE = old
        self.assertEqual(x.unsubscribed, ["S1"])
        self.assertIn(("sub", "n1", ("RRC.ConnMean",)), sent)
        st = x.subscription_state["n1"]
        self.assertEqual((st["state"], st["subscription_id"], st["signature"]), ("pending", "S2", "B"))
        self.assertEqual(x.sub_owner, {"S2": "n1"})


if __name__ == "__main__":
    unittest.main()
