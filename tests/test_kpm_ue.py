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
from lib import e2_nodes, kpm_ue
from lib.cell_load_reports import CellLoadCodec

DU = "gnbd_001_001_000001_0"
CUCP = "gnb_001_001_000001"
PACKER = CellLoadCodec()


def fixture(name):
    with open(os.path.join(HERE, "fixtures", "nodeb_{}.json".format(name))) as f:
        return json.load(f)


def roundtrip(msg):
    return PACKER.decode_report(PACKER.asn_codec.encode("E2SM-KPM-IndicationMessage", msg))


def info(names):
    return [{"measType": ("measName", n), "labelInfoList": [{"measLabel": {"noLabel": "true"}}]} for n in names]


def du_ue(f1ap_id):
    return ("gNB-DU-UEID", {"gNB-CU-UE-F1AP-ID": f1ap_id})


class ActionDefinitions(unittest.TestCase):
    def decode(self, raw):
        return PACKER.asn_codec.decode("E2SM-KPM-ActionDefinition", raw)

    def test_style2_names_the_ue_as_gnb_du_ueid(self):
        d = self.decode(PACKER.encode_ue_action(7, ["DRB.UEThpDl"], 10000))
        self.assertEqual(d["ric-Style-Type"], 2)
        body = d["actionDefinition-formats"][1]
        self.assertEqual(body["ueID"], du_ue(7))
        self.assertEqual(body["subscriptInfo"]["measInfoList"], info(["DRB.UEThpDl"]))

    def test_style3_one_condition_per_metric(self):
        d = self.decode(PACKER.encode_condition_action(kpm_ue.style3_conditions(), ["DRB.UEThpDl", "DRB.UEThpUl"], 10000))
        conds = d["actionDefinition-formats"][1]["measCondList"]
        self.assertEqual([c["measType"][1] for c in conds], ["DRB.UEThpDl", "DRB.UEThpUl"])
        self.assertEqual(conds[0]["matchingCond"], [{"matchingCondChoice": ("measLabel", {"noLabel": "true"})}])

    def test_style4_condition_and_metrics(self):
        cond = kpm_ue.parse_test_condition("ul-rSRP:lessthan:1000")
        d = self.decode(PACKER.encode_matched_ue_action(kpm_ue.style4_conditions(cond), ["DRB.UEThpDl"], 10000))
        body = d["actionDefinition-formats"][1]
        self.assertEqual(d["ric-Style-Type"], 4)
        self.assertEqual(body["matchingUeCondList"][0]["testCondInfo"],
                         {"testType": ("ul-rSRP", "true"), "testExpr": "lessthan", "testValue": ("valueInt", 1000)})
        self.assertEqual(body["subscriptionInfo"]["granulPeriod"], 10000)

    def test_style5_lists_every_ue(self):
        d = self.decode(PACKER.encode_ue_list_action([3, 9], ["DRB.UEThpDl"], 10000))
        ids = [u["ueID"] for u in d["actionDefinition-formats"][1]["matchingUEidList"]]
        self.assertEqual(ids, [du_ue(3), du_ue(9)])


class Indications(unittest.TestCase):
    def test_format3_two_ues_with_no_value(self):
        msg = {"indicationMessage-formats": ("indicationMessage-Format3", {"ueMeasReportList": [
            {"ueID": du_ue(0), "measReport": {"measData": [{"measRecord": [("real", 1250.5), ("integer", 40)]}],
                                              "measInfoList": info(["DRB.UEThpDl", "DRB.RlcSduTransmittedVolumeDL"]),
                                              "granulPeriod": 10000}},
            {"ueID": du_ue(1), "measReport": {"measData": [{"measRecord": [("noValue", None), ("integer", 0)]}],
                                              "measInfoList": info(["DRB.UEThpDl", "DRB.RlcSduTransmittedVolumeDL"]),
                                              "granulPeriod": 10000}}]})}
        reports, gran = kpm_ue.parse_ue_indication(roundtrip(msg))
        self.assertEqual(gran, 10000)
        by_key = {r["ue"]["key"]: r for r in reports}
        self.assertEqual(sorted(by_key), ["f1ap:0", "f1ap:1"])
        self.assertEqual(by_key["f1ap:0"]["metrics"], {"DRB.UEThpDl": 1250.5, "DRB.RlcSduTransmittedVolumeDL": 40})
        self.assertEqual(by_key["f1ap:1"]["metrics"]["DRB.UEThpDl"], None)
        self.assertEqual(by_key["f1ap:1"]["ue"]["gnb_cu_ue_f1ap_id"], 1)

    def test_format3_takes_the_latest_granularity_period(self):
        msg = {"indicationMessage-formats": ("indicationMessage-Format3", {"ueMeasReportList": [
            {"ueID": du_ue(4), "measReport": {"measData": [{"measRecord": [("integer", 1)]},
                                                           {"measRecord": [("integer", 2)]}],
                                              "measInfoList": info(["DRB.UEThpUl"]), "granulPeriod": 1000}}]})}
        reports, _ = kpm_ue.parse_ue_indication(roundtrip(msg))
        self.assertEqual(reports[0]["metrics"], {"DRB.UEThpUl": 2})

    def test_format2_as_ocudu_fills_only_the_first_condition(self):
        msg = {"indicationMessage-formats": ("indicationMessage-Format2", {
            "measData": [{"measRecord": [("real", 10.0), ("real", 20.0)]}],
            "measCondUEidList": [
                {"measType": ("measName", "DRB.UEThpDl"),
                 "matchingCond": kpm_ue.style3_conditions(),
                 "matchingUEidList": [{"ueID": du_ue(0)}, {"ueID": du_ue(5)}]},
                {"measType": ("measName", "DRB.UEThpUl"), "matchingCond": kpm_ue.style3_conditions()}],
            "granulPeriod": 10000})}
        reports, gran = kpm_ue.parse_ue_indication(roundtrip(msg))
        self.assertEqual({r["ue"]["key"]: r["metrics"] for r in reports},
                         {"f1ap:0": {"DRB.UEThpDl": 10.0}, "f1ap:5": {"DRB.UEThpDl": 20.0}})

    def test_format2_standard_one_value_per_condition(self):
        msg = {"indicationMessage-formats": ("indicationMessage-Format2", {
            "measData": [{"measRecord": [("real", 100.0), ("real", 7.0)]}],
            "measCondUEidList": [
                {"measType": ("measName", "DRB.UEThpDl"), "matchingCond": kpm_ue.style3_conditions(),
                 "matchingUEidList": [{"ueID": du_ue(1)}, {"ueID": du_ue(2)}]},
                {"measType": ("measName", "DRB.UEThpUl"), "matchingCond": kpm_ue.style3_conditions(),
                 "matchingUEidList": [{"ueID": du_ue(1)}, {"ueID": du_ue(2)}]}]})}
        reports, _ = kpm_ue.parse_ue_indication(roundtrip(msg))
        self.assertEqual([(r["ue"]["key"], r["ue"]["matching_ues"], r["metrics"]) for r in reports],
                         [("condition:0", ["f1ap:1", "f1ap:2"], {"DRB.UEThpDl": 100.0}),
                          ("condition:1", ["f1ap:1", "f1ap:2"], {"DRB.UEThpUl": 7.0})])

    def test_format1_on_style2_uses_the_subscribed_ue(self):
        msg = {"indicationMessage-formats": ("indicationMessage-Format1", {
            "measData": [{"measRecord": [("integer", 12)]}], "measInfoList": info(["DRB.UEThpDl"]),
            "granulPeriod": 10000})}
        reports, _ = kpm_ue.parse_ue_indication(roundtrip(msg), kpm_ue.du_ue_id(3))
        self.assertEqual(reports, [{"ue": {"type": "gNB-DU-UEID", "gnb_cu_ue_f1ap_id": 3, "key": "f1ap:3"},
                                    "metrics": {"DRB.UEThpDl": 12}}])
        with self.assertRaises(ValueError):
            kpm_ue.parse_ue_indication(roundtrip(msg))


class Settings(unittest.TestCase):
    def test_conditions(self):
        self.assertEqual(kpm_ue.parse_test_condition("sNSSAI:present"),
                         {"testType": ("sNSSAI", "true"), "testExpr": "present"})
        for bad in ("speed:lessthan:1", "cQI:around:3", "cQI:equal:3:4", ""):
            with self.assertRaises(ValueError):
                kpm_ue.parse_test_condition(bad)

    def test_ue_ids(self):
        self.assertEqual(kpm_ue.parse_ue_ids(" 0, 7,0x10 "), [0, 7, 16])
        with self.assertRaises(ValueError):
            kpm_ue.parse_ue_ids("-1")

    def test_style_needing_ids_without_ids_is_disabled(self):
        x = bare_xapp()
        old = (ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS)
        ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS = "5", ""
        try:
            plan = x.load_ue_plan()
        finally:
            ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS = old
        self.assertFalse(plan["enabled"])

    def test_style5_needs_two_ids(self):
        x = bare_xapp()
        old = (ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS)
        try:
            ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS = "5", "7"
            self.assertFalse(x.load_ue_plan()["enabled"])
            ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS = "5", "7,8"
            self.assertEqual(x.load_ue_plan()["ue_ids"], [7, 8])
        finally:
            ho_xapp.KPM_UE_STYLE, ho_xapp.KPM_UE_IDS = old

    def test_du_offers_ue_styles_cucp_does_not(self):
        du = e2_nodes.capabilities(fixture(DU))
        cucp = e2_nodes.capabilities(fixture(CUCP))
        self.assertTrue(all(e2_nodes.kpm_offers_style(du, s) for s in kpm_ue.UE_STYLES))
        self.assertFalse(any(e2_nodes.kpm_offers_style(cucp, s) for s in kpm_ue.UE_STYLES))
        ok, missing = e2_nodes.kpm_offered(du, ho_xapp.KPM_METRICS_UE + ["RACH.PreambleDedCell"], 4)
        self.assertEqual(ok, ho_xapp.KPM_METRICS_UE)
        self.assertEqual(missing, ["RACH.PreambleDedCell"])


def bare_xapp(plan=None):
    x = ho_xapp.HandoverXapp.__new__(ho_xapp.HandoverXapp)
    x.active_feeds = {}
    x.early_feed_outcomes = {}
    x.metrics_lock = threading.Lock()
    x.nodes_lock = threading.Lock()
    x.feeds_lock = threading.Lock()
    x.subscription_state = {}
    x.sub_owner = {}
    x.pending_outcomes = {}
    x.pending_deletes = set()
    x.kpm_subscribed = set()
    x.node_caps = {}
    x.node_stamps = {}
    x.cell_metrics = {}
    x.ue_metrics = {}
    x.indication_count = 0
    x.waiting_for_nodes = None
    x.unsubscribed = []
    x.close_e2_feed = lambda sid: x.unsubscribed.append(sid) or 204
    x.ue_plan = plan or {"enabled": True, "style": 4, "metrics": ["DRB.UEThpDl", "DRB.UEThpUl"],
                         "condition": kpm_ue.parse_test_condition("ul-rSRP:lessthan:1000")}
    return x


class FakeKpm(object):
    def __init__(self):
        self.calls = []

    def bind_function_id(self, fid):
        self.calls.append(("func", fid))

    def _sub(self, style, node, metrics, extra, cb):
        self.calls.append((style, node, tuple(metrics), extra))
        self.cb = cb
        return "S{}-{}".format(style, len(self.calls))

    def start_cell_report(self, node, period, metrics, gran, cb):
        return self._sub(1, node, metrics, None, cb)

    def start_ue_report(self, node, period, ue_id, metrics, gran, cb):
        return self._sub(2, node, metrics, ue_id, cb)

    def start_condition_report(self, node, period, conds, metrics, gran, cb):
        return self._sub(3, node, metrics, json.dumps(conds), cb)

    def start_matched_ue_report(self, node, period, conds, metrics, gran, cb):
        return self._sub(4, node, metrics, json.dumps(conds), cb)

    def start_ue_list_report(self, node, period, ue_ids, metrics, gran, cb):
        return self._sub(5, node, metrics, tuple(ue_ids), cb)


def run_poll(x, current):
    caps = {n: dict(e2_nodes.capabilities(fixture(n)), signature="sig") for n in current}
    x.refresh_nodes = lambda: (set(caps), set(current), caps)
    old = ho_xapp.KPM_SUBSCRIBE
    ho_xapp.KPM_SUBSCRIBE = True
    try:
        x.try_kpm_subscribe()
    finally:
        ho_xapp.KPM_SUBSCRIBE = old


class Lifecycle(unittest.TestCase):
    def test_style4_only_on_the_du(self):
        x = bare_xapp()
        x.load_monitor = FakeKpm()
        run_poll(x, [DU, CUCP])
        subs = [c for c in x.load_monitor.calls if c[0] != "func"]
        self.assertIn((4, DU, ("DRB.UEThpDl", "DRB.UEThpUl"),
                       json.dumps([{"testCondInfo": {"testType": ["ul-rSRP", "true"], "testExpr": "lessthan",
                                                     "testValue": ["valueInt", 1000]}}])), subs)
        self.assertEqual(sorted((c[0], c[1]) for c in subs), [(1, CUCP), (1, DU), (4, DU)])
        self.assertEqual(x.subscription_state[DU + "#ue"]["state"], "pending")
        self.assertEqual(x.sub_owner[x.subscription_state[DU + "#ue"]["subscription_id"]], DU + "#ue")

    def test_style2_one_subscription_per_ue(self):
        x = bare_xapp({"enabled": True, "style": 2, "metrics": ["DRB.UEThpDl"], "ue_ids": [0, 4]})
        x.load_monitor = FakeKpm()
        run_poll(x, [DU])
        subs = sorted((c[0], c[3]) for c in x.load_monitor.calls if c[0] == 2)
        self.assertEqual(subs, [(2, 0), (2, 4)])
        self.assertIn(DU + "#ue:4", x.subscription_state)

    def test_indications_stored_and_shown(self):
        x = bare_xapp()
        slot = DU + "#ue"
        x.kpm_subscribed.add(slot)
        x.subscription_state[slot] = {"state": "active", "subscription_id": "S", "failures": 2}
        msg = roundtrip({"indicationMessage-formats": ("indicationMessage-Format3", {"ueMeasReportList": [
            {"ueID": du_ue(2), "measReport": {"measData": [{"measRecord": [("real", 5.5)]}],
                                              "measInfoList": info(["DRB.UEThpDl"]), "granulPeriod": 10000}}]})})
        x.make_ue_handler(slot, None)(DU, 7, None, msg)
        self.assertEqual(x.subscription_state[slot]["failures"], 0)
        ues = x.fresh_ues()
        self.assertEqual([(u[1], u[2]["ue"]["key"], u[2]["metrics"]) for u in ues],
                         [(DU, "f1ap:2", {"DRB.UEThpDl": 5.5})])
        x.ue_metrics[slot]["ues"]["f1ap:2"]["updated_at"] -= 3600
        self.assertEqual(x.fresh_ues(), [])

    def test_indication_after_forget_is_ignored(self):
        x = bare_xapp()
        msg = roundtrip({"indicationMessage-formats": ("indicationMessage-Format3", {"ueMeasReportList": [
            {"ueID": du_ue(2), "measReport": {"measData": [{"measRecord": [("real", 5.5)]}],
                                              "measInfoList": info(["DRB.UEThpDl"])}}]})})
        x.make_ue_handler(DU + "#ue", None)(DU, 7, None, msg)
        self.assertEqual(x.ue_metrics, {})

    def test_silent_ue_subscription_is_not_expired(self):
        x = bare_xapp()
        now = time.time()
        x.kpm_subscribed.update({DU + "#ue", DU + "#ue:3"})
        x.subscription_state = {
            DU + "#ue": {"state": "active", "subscription_id": "A", "active_at": now - 3600},
            DU + "#ue:3": {"state": "pending", "subscription_id": "B", "subscribed_at": now - 3600}}
        x.kpm_watchdog(now)
        self.assertEqual(x.subscription_state[DU + "#ue"]["state"], "active")
        self.assertEqual(x.subscription_state[DU + "#ue:3"]["state"], "failed")
        self.assertEqual(x.unsubscribed, ["B"])

    def test_silent_cell_renews_the_ue_subscription_of_the_same_node(self):
        x = bare_xapp()
        now = time.time()
        x.kpm_subscribed.update({DU, DU + "#ue", CUCP + "#ue"})
        x.subscription_state = {
            DU: {"state": "active", "subscription_id": "C", "active_at": now - 3600},
            DU + "#ue": {"state": "active", "subscription_id": "U", "active_at": now - 3600},
            CUCP + "#ue": {"state": "active", "subscription_id": "O", "active_at": now - 3600}}
        x.cell_metrics = {CUCP: {"updated_at": now}}
        x.kpm_watchdog(now)
        self.assertEqual(x.subscription_state[DU + "#ue"]["state"], "failed")
        self.assertEqual(x.subscription_state[CUCP + "#ue"]["state"], "active")
        self.assertEqual(sorted(x.unsubscribed), ["C", "U"])

    def test_disconnected_node_drops_its_ue_subscription(self):
        x = bare_xapp()
        slot = DU + "#ue"
        x.kpm_subscribed.add(slot)
        x.subscription_state[slot] = {"state": "active", "subscription_id": "U1", "signature": "sig"}
        x.sub_owner["U1"] = slot
        x.ue_metrics[slot] = {"node": DU, "ues": {}}
        x.load_monitor = FakeKpm()
        run_poll(x, [CUCP])
        self.assertNotIn(slot, x.subscription_state)
        self.assertNotIn(slot, x.ue_metrics)
        self.assertEqual(x.unsubscribed, ["U1"])

    def test_evidence_lists_ues_of_the_same_gnb(self):
        x = bare_xapp()
        x.node_caps = {CUCP: {"gnb": "g", "role": "gNB"}, DU: {"gnb": "g", "role": "gNB-DU"}}
        x.ue_metrics[DU + "#ue"] = {"node": DU, "ues": {"f1ap:2": {
            "ue": {"key": "f1ap:2"}, "metrics": {}, "updated_at": time.time()}}}
        self.assertEqual(x.ran_evidence(CUCP)["ues_reported"], ["f1ap:2"])


if __name__ == "__main__":
    unittest.main()
