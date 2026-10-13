#!/usr/bin/env python3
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

"""Turns an A1 policy into an inter-gNB Xn handover over E2SM-RC. See README.md."""

import argparse
import json
import math
import os
import signal
import sys
import threading
import time

import logging

import requests

import ricxappframe.xapp_rest as ricrest

from lib import e2_nodes
from lib import kpm_ue
from lib.xapp_core import XappCore

A1_POLICY_REQ = 20010
A1_POLICY_RESP = 20011
RIC_CONTROL_ACK = 12041
RIC_CONTROL_FAILURE = 12042

DEFAULT_POLICY_TYPE_ID = 20100
E2MGR_URI = os.getenv("E2MGR_URI", "http://service-ricplt-e2mgr-http.ricplt:3800")
E2SM_RC_OID = e2_nodes.E2SM_RC_OID
E2SM_KPM_OID = e2_nodes.E2SM_KPM_OID
RAN_FUNC_ID_OVERRIDE = os.getenv("RAN_FUNC_ID")


def _metric_list(name, default):
    return [m.strip() for m in os.getenv(name, default).split(",") if m.strip()]


KPM_SUBSCRIBE = os.getenv("KPM_SUBSCRIBE", "false").lower() == "true"
KPM_REPORT_PERIOD_MS = int(os.getenv("KPM_REPORT_PERIOD_MS", "10000"))
KPM_GRANULARITY_MS = int(os.getenv("KPM_GRANULARITY_MS", "10000"))
KPM_METRICS = _metric_list("KPM_METRICS", "RRC.ConnMean,RRC.ConnMax,RRC.ConnEstabAtt")
KPM_METRICS_DU = _metric_list("KPM_METRICS_DU", "RRU.PrbUsedDl,RRU.PrbUsedUl,RRU.PrbAvailDl,DRB.UEThpDl,DRB.UEThpUl")
KPM_METRICS_CU_UP = _metric_list("KPM_METRICS_CU_UP", "DRB.PacketSuccessRateUlgNBUu,DRB.PdcpReordDelayUl")
KPM_METRICS_BY_ROLE = {
    e2_nodes.ROLE_GNB: KPM_METRICS,
    e2_nodes.ROLE_DU: KPM_METRICS_DU,
    e2_nodes.ROLE_CU_UP: KPM_METRICS_CU_UP,
    e2_nodes.ROLE_OTHER: KPM_METRICS,
}
KPM_RETRY_MAX_S = float(os.getenv("KPM_RETRY_MAX_S", "600"))
KPM_UE_SUBSCRIBE = os.getenv("KPM_UE_SUBSCRIBE", "true").lower() == "true"
KPM_UE_STYLE = os.getenv("KPM_UE_STYLE", "4")
KPM_METRICS_UE = _metric_list(
    "KPM_METRICS_UE", "DRB.UEThpDl,DRB.UEThpUl,DRB.RlcSduTransmittedVolumeDL,DRB.RlcSduTransmittedVolumeUL")
KPM_UE_CONDITION = os.getenv("KPM_UE_CONDITION", "ul-rSRP:lessthan:1000")
KPM_UE_IDS = os.getenv("KPM_UE_IDS", "")
KPM_UE_SCHEDULER_METRICS = ("RRU.PrbUsedDl", "RRU.PrbUsedUl", "RRU.PrbTotDl", "RRU.PrbTotUl", "DRB.AirIfDelayUl")
UE_SLOT = "#ue"

APPMGR_URI = os.getenv("APPMGR_URI", "http://service-ricplt-appmgr-http.ricplt:8080")
XAPP_REGISTER = os.getenv("XAPP_REGISTER", "true").lower() == "true"
XAPP_DESCRIPTOR = os.getenv("XAPP_DESCRIPTOR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "config-file.json"))
XAPP_HTTP_ENDPOINT = os.getenv("XAPP_HTTP_ENDPOINT", "")
XAPP_RMR_ENDPOINT = os.getenv("XAPP_RMR_ENDPOINT", "")
PREFLIGHT = os.getenv("PREFLIGHT", "true").lower() == "true"
PREFLIGHT_MAX_AGE_S = float(os.getenv("PREFLIGHT_MAX_AGE_S", "0")) or (3 * KPM_REPORT_PERIOD_MS / 1000.0)

CONTROL_AWAIT = os.getenv("CONTROL_AWAIT", "true").lower() == "true"
CONTROL_TIMEOUT_S = float(os.getenv("CONTROL_TIMEOUT_S", "5"))

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s.%(msecs)03dZ %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
logging.Formatter.converter = time.gmtime
log = logging.getLogger("handover-xapp")


def finite(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [finite(v) for v in obj]
    return obj


class HandoverXapp(XappCore):
    def __init__(self, config, http_server_port, rmr_port, policy_type_id):
        super(HandoverXapp, self).__init__(config, http_server_port, rmr_port)
        self.policy_type_id = policy_type_id
        self.handler_id = os.getenv("HOSTNAME", "handover-xapp")
        self.rmr_hooks[A1_POLICY_REQ] = self.a1_policy_handler
        self.rmr_hooks[RIC_CONTROL_ACK] = self.control_outcome_handler
        self.rmr_hooks[RIC_CONTROL_FAILURE] = self.control_outcome_handler
        self.indication_count = 0
        self.kpm_subscribed = set()
        self.cell_metrics = {}
        self.ue_metrics = {}
        self.ue_plan = self.load_ue_plan()
        self.subscription_state = {}
        self.metrics_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending_controls = {}
        self.node_locks = {}
        self.send_lock = threading.Lock()
        self.e2sm_lock = threading.Lock()
        self.pending_outcomes = {}
        self.pending_deletes = set()
        self.nodes_lock = threading.Lock()
        self.node_caps = {}
        self.node_stamps = {}
        self.sub_owner = {}
        self.registration = {"state": "not checked"}
        self.waiting_for_nodes = None
        self.register_http_endpoints()

    def on_feed_outcome(self, subscription_id, e2_event_instance_id, failed, instance):
        with self.metrics_lock:
            node_id = self.sub_owner.get(subscription_id)
            if node_id is None:
                self.pending_outcomes[subscription_id] = (e2_event_instance_id, failed, instance, time.time())
                return
            state = self.subscription_state.setdefault(node_id, {})
            if state.get("subscription_id") != subscription_id:
                return
            if failed:
                cause = {k: instance.get(k) for k in ("ErrorCause", "ErrorSource", "TimeoutType")
                         if (instance.get(k) or "").strip()}
                failures = state.get("failures", 0) + 1
                delay = self.backoff_s(failures)
                state.update({"state": "failed", "cause": cause or "E2EventInstanceId 0", "failures": failures,
                              "retry_at": time.time() + delay})
                self.kpm_subscribed.discard(node_id)
            else:
                state.update({"state": "active", "e2_event_instance_id": e2_event_instance_id,
                              "cause": None, "retry_at": None, "active_at": time.time()})
        if failed:
            log.error("[KPM] subscription to {} FAILED ({}), retry in {:.0f}s".format(
                node_id, state["cause"], state["retry_at"] - time.time()))
        else:
            log.info("[KPM] subscription to {} active, E2 event instance {}".format(node_id, e2_event_instance_id))

    @staticmethod
    def slot_node(slot):
        return slot.split("#", 1)[0]

    @staticmethod
    def is_cell_slot(slot):
        return "#" not in slot

    def load_ue_plan(self):
        if not KPM_UE_SUBSCRIBE:
            return {"enabled": False, "reason": "KPM_UE_SUBSCRIBE=false"}
        try:
            style = int(KPM_UE_STYLE)
            if style not in kpm_ue.UE_STYLES:
                raise ValueError("KPM_UE_STYLE must be one of {}".format(kpm_ue.UE_STYLES))
            if not KPM_METRICS_UE:
                raise ValueError("KPM_METRICS_UE is empty")
            plan = {"enabled": True, "style": style, "metrics": list(KPM_METRICS_UE)}
            if style == 4:
                plan["condition"] = kpm_ue.parse_test_condition(KPM_UE_CONDITION)
            if style in kpm_ue.STYLES_NEEDING_UE_IDS:
                plan["ue_ids"] = kpm_ue.parse_ue_ids(KPM_UE_IDS)
                if not plan["ue_ids"]:
                    raise ValueError("KPM_UE_STYLE {} needs KPM_UE_IDS (gNB-CU-UE-F1AP-ID list, from "
                                     "/ric/v1/ues with style 4)".format(style))
                if style == 5 and len(plan["ue_ids"]) < 2:
                    raise ValueError("KPM_UE_STYLE 5 needs at least 2 ids in KPM_UE_IDS (E2SM-KPM "
                                     "MatchingUEidPerSubList is SIZE(2..)); use style 2 for one UE")
        except ValueError as e:
            log.error("[KPM-UE] UE-level measurements disabled: {}".format(e))
            return {"enabled": False, "reason": str(e)}
        if style == 3 and len(plan["metrics"]) > 1:
            log.warning("[KPM-UE] style 3 sends one condition per metric; OCUDU fills "
                        "only the first condition that has UEs, so expect {} only".format(plan["metrics"][0]))
        risky = [m for m in plan["metrics"] if m in KPM_UE_SCHEDULER_METRICS]
        if risky and style in (4, 5):
            log.warning("[KPM-UE] {} come from the gNB scheduler, the UE list from RLC. In OCUDU "
                        "style {} then indexes past the end of its value list for a moment "
                        "after a UE leaves. Prefer the DRB.* RLC metrics".format(risky, style))
        log.info("[KPM-UE] UE-level measurements: style {} metrics {}{}{}".format(
            style, plan["metrics"],
            " condition {}".format(KPM_UE_CONDITION) if style == 4 else "",
            " UEs (gNB-CU-UE-F1AP-ID) {}".format(plan["ue_ids"]) if "ue_ids" in plan else ""))
        return plan

    def ue_slots(self, node_id):
        plan = self.ue_plan
        if not plan.get("enabled"):
            return []
        if plan["style"] == 2:
            return [("{}{}:{}".format(node_id, UE_SLOT, ue_id), ue_id) for ue_id in plan["ue_ids"]]
        return [(node_id + UE_SLOT, None)]

    def make_ue_handler(self, slot, single_ue_id):
        single_ue = kpm_ue.du_ue_id(single_ue_id) if single_ue_id is not None else None

        def handler(e2_agent_id, subscription_id, indication_hdr, indication_msg):
            self.ue_indication_handler(slot, single_ue, e2_agent_id, subscription_id, indication_msg)
        return handler

    def ue_indication_handler(self, slot, single_ue, e2_agent_id, subscription_id, indication_msg):
        self.indication_count += 1
        try:
            reports, granularity = kpm_ue.parse_ue_indication(indication_msg, single_ue)
        except Exception as e:
            log.error("[KPM-UE] indication #{} from {} - decode failed: {}: {}".format(
                self.indication_count, e2_agent_id, type(e).__name__, e))
            return
        now = time.time()
        with self.metrics_lock:
            if slot not in self.kpm_subscribed:
                return
            entry = self.ue_metrics.setdefault(slot, {"node": self.slot_node(slot), "indication_count": 0})
            entry["ues"] = {r["ue"]["key"]: {"ue": r["ue"], "metrics": r["metrics"], "updated_at": now}
                            for r in reports}
            entry["updated_at"] = now
            entry["granularity_ms"] = granularity
            entry["subscription_id"] = subscription_id
            entry["indication_count"] += 1
            st = self.subscription_state.get(slot)
            if st is not None:
                st["failures"] = 0
        for r in reports:
            log.info("[KPM-UE] indication #{} from {} ue {} {}".format(
                self.indication_count, e2_agent_id, r["ue"]["key"],
                " ".join("{}={}".format(k, v) for k, v in sorted(r["metrics"].items())) or "(no metrics)"))
        if not reports:
            log.info("[KPM-UE] indication #{} from {}: no UEs".format(self.indication_count, e2_agent_id))

    def fresh_ues(self, now=None):
        now = now or time.time()
        limit = max(3 * KPM_REPORT_PERIOD_MS / 1000.0, 30.0)
        out = []
        with self.metrics_lock:
            for slot, entry in self.ue_metrics.items():
                for ue in (entry.get("ues") or {}).values():
                    age = now - ue["updated_at"]
                    if age <= limit:
                        out.append((slot, entry.get("node"), ue, age))
        return out

    def push_rmr(self, e2_node_id, payload, mtype, retries=5):
        with self.send_lock:
            return super(HandoverXapp, self).push_rmr(e2_node_id, payload, mtype, retries)

    def node_lock(self, e2_node_id):
        with self.pending_lock:
            lock = self.node_locks.get(e2_node_id)
            if lock is None:
                lock = threading.Lock()
                self.node_locks[e2_node_id] = lock
            return lock

    def control_outcome_handler(self, summary, payload, sbuf):
        outcome = "ACK" if summary["message type"] == RIC_CONTROL_ACK else "FAILURE"
        try:
            e2_node_id = summary["meid"].decode("utf-8").rstrip("\x00").strip()
        except Exception:
            e2_node_id = ""

        try:
            request_id = e2_nodes.ric_request_id(payload)
        except Exception:
            request_id = None

        with self.pending_lock:
            entry = self.pending_controls.get(e2_node_id)
            if entry is None and not e2_node_id and len(self.pending_controls) == 1:
                e2_node_id, entry = next(iter(self.pending_controls.items()))
            stale = (entry is not None and request_id is not None and entry.get("requestor_id") is not None
                     and request_id[0] != entry["requestor_id"])
            if entry is not None and not stale:
                entry["outcome"] = outcome

        if entry is None or stale:
            log.warning("[E2] RIC Control {} for meid '{}' request {} with no matching handover waiting{} - ignoring".format(
                outcome, e2_node_id, request_id,
                " (waiting for requestor {})".format(entry.get("requestor_id")) if stale else ""))
            return

        log.info("[E2] RIC Control {} from {} (RIC request {})".format(outcome, e2_node_id, request_id))
        entry["event"].set()

    def a1_policy_handler(self, summary, payload, sbuf):
        policy_type_id = self.policy_type_id
        policy_instance_id = None
        try:
            req = json.loads(payload)
            operation = req.get("operation")
            policy_instance_id = req.get("policy_instance_id")
            policy_type_id = int(req.get("policy_type_id", -1))
        except Exception as e:
            log.error("[A1] cannot parse policy: {}: {}".format(type(e).__name__, e))
            self.send_a1_response(policy_type_id, policy_instance_id, "ERROR",
                                  reason="malformed A1 policy: {}: {}".format(type(e).__name__, e))
            return

        log.info("[A1] {} policy_type={} instance={}".format(operation, policy_type_id, policy_instance_id))

        if policy_type_id != self.policy_type_id:
            log.warning("[A1] ignoring policy type {} (mine is {})".format(policy_type_id, self.policy_type_id))
            return

        if operation == "DELETE":
            self.send_a1_response(policy_type_id, policy_instance_id, "OK")
            return
        if operation not in ("CREATE", "UPDATE"):
            return

        try:
            p = req.get("payload", {})
            if isinstance(p, str):
                p = json.loads(p)
            if not isinstance(p, dict):
                raise ValueError("policy payload must be a JSON object, got {}".format(type(p).__name__))
        except Exception as e:
            log.error("[A1] cannot parse policy payload: {}: {}".format(type(e).__name__, e))
            self.send_a1_response(policy_type_id, policy_instance_id, "ERROR",
                                  reason="malformed policy payload: {}: {}".format(type(e).__name__, e))
            return

        worker = threading.Thread(
            target=self.run_policy, args=(policy_type_id, policy_instance_id, p), daemon=True)
        worker.start()

    def run_policy(self, policy_type_id, policy_instance_id, p):
        try:
            evidence = self.execute_handover(p)
            self.send_a1_response(policy_type_id, policy_instance_id, "OK", ran=evidence)
        except Exception as e:
            log.error("[A1] handover failed: {}".format(e))
            self.send_a1_response(policy_type_id, policy_instance_id, "ERROR", reason=str(e))

    def send_a1_response(self, policy_type_id, policy_instance_id, status, reason=None, ran=None):
        resp = {
            "policy_type_id": policy_type_id,
            "policy_instance_id": policy_instance_id,
            "handler_id": self.handler_id,
            "status": status,
        }
        if reason:
            resp["reason"] = reason
        if ran:
            resp["ran"] = ran
        self.push_rmr("", json.dumps(finite(resp), default=str, allow_nan=False).encode(), A1_POLICY_RESP)
        log.info("[A1] responded {} for instance {}".format(status, policy_instance_id))

    def execute_handover(self, p):
        for field in ("amf_ue_ngap_id", "target_nr_cell_id", "plmn"):
            if field not in p:
                raise ValueError("policy payload missing required field '{}'".format(field))

        amf_ue_ngap_id = int(p["amf_ue_ngap_id"])
        gnb_cu_ue_f1ap_id = int(p.get("gnb_cu_ue_f1ap_id", amf_ue_ngap_id))
        plmn = str(p["plmn"])
        target = p["target_nr_cell_id"]
        target_nr_cell_id = int(target, 16) if isinstance(target, str) else int(target)

        e2_node_id = p.get("e2_node_id")
        if e2_node_id:
            self.check_explicit_node(e2_node_id)
        else:
            e2_node_id = self.resolve_source_gnb()

        with self.node_lock(e2_node_id):
            self.preflight(e2_node_id)
            rc_func_id = self.rc_function_id(e2_node_id)

            event = threading.Event()
            with self.pending_lock:
                self.pending_controls[e2_node_id] = {"event": event, "outcome": None}

            log.info("[E2] control handover: e2_node={} ue(amf_ue_ngap_id)={} f1ap_id={} plmn={} target_nci=0x{:x}".format(
                e2_node_id, amf_ue_ngap_id, gnb_cu_ue_f1ap_id, plmn, target_nr_cell_id))
            try:
                with self.e2sm_lock:
                    self.handover_ctrl.bind_function_id(rc_func_id)
                    sent = self.handover_ctrl.order_ue_handover(
                        e2_node_id, amf_ue_ngap_id, gnb_cu_ue_f1ap_id, plmn, target_nr_cell_id)
                    requestor_id = self.handover_ctrl.requester_no
                    with self.pending_lock:
                        self.pending_controls[e2_node_id]["requestor_id"] = requestor_id
                log.info("[E2] RIC Control Request sent to {} with RIC requestor id {}".format(e2_node_id, requestor_id))
                if not sent:
                    raise RuntimeError(
                        "RIC Control Request to {} was not routed by RMR. The node is CONNECTED in the E2 "
                        "Manager, so this is a routing fault, not a dead node - check that a route for "
                        "message type 12040 with this meid exists in the Routing Manager".format(e2_node_id))
                control = self.await_control_outcome(e2_node_id, event)
            finally:
                with self.pending_lock:
                    self.pending_controls.pop(e2_node_id, None)

        evidence = self.ran_evidence(e2_node_id)
        evidence["control"] = control
        return evidence

    def await_control_outcome(self, e2_node_id, event):
        if not CONTROL_AWAIT:
            return "sent, not awaited"

        if not event.wait(CONTROL_TIMEOUT_S):
            raise RuntimeError(
                "no RIC Control Acknowledge or Failure from '{}' within {:.0f}s. The request was "
                "sent and routed, so the handover may or may not have run - treat it as "
                "unconfirmed".format(e2_node_id, CONTROL_TIMEOUT_S))

        with self.pending_lock:
            entry = self.pending_controls.get(e2_node_id) or {}
            outcome = entry.get("outcome")

        if outcome == "ACK":
            return "acknowledged"

        raise RuntimeError(
            "gNB '{}' rejected the handover with a RIC Control Failure. Usual causes: the UE is "
            "not on this gNB (check amf_ue_ngap_id), or the target cell is not a configured "
            "neighbour of it".format(e2_node_id))

    def preflight(self, e2_node_id):
        if not PREFLIGHT:
            return

        try:
            known, connected = self.e2_nodes()
        except Exception as e:
            raise RuntimeError(
                "pre-flight: cannot reach the E2 Manager at {} ({}: {}) - the RIC platform itself "
                "may be unhealthy".format(E2MGR_URI, type(e).__name__, e))

        if e2_node_id not in known:
            raise RuntimeError(
                "pre-flight: '{}' is not an E2 node known to the RIC. Known nodes: {}. "
                "Correct e2_node_id in the policy".format(e2_node_id, sorted(known) or "none"))

        if e2_node_id not in connected:
            raise RuntimeError(
                "pre-flight: source gNB '{}' is known to the RIC but not CONNECTED. Connected "
                "nodes: {}. Start the gNB".format(e2_node_id, connected or "none"))

        if not KPM_SUBSCRIBE:
            return

        with self.metrics_lock:
            entry = self.cell_metrics.get(e2_node_id)
            subscribed = e2_node_id in self.kpm_subscribed

        if entry is None:
            log.warning("[PRE] {} is CONNECTED but has sent no measurement report yet "
                  "(subscribed={}) - proceeding".format(e2_node_id, subscribed))
            return

        age = time.time() - entry["updated_at"]
        if age > PREFLIGHT_MAX_AGE_S:
            raise RuntimeError(
                "pre-flight: source gNB '{}' is CONNECTED but its last measurement report is "
                "{:.0f}s old (limit {:.0f}s). The E2 association is likely stale - the handover "
                "would probably be silently lost".format(e2_node_id, age, PREFLIGHT_MAX_AGE_S))

        log.info("[PRE] {} healthy: report {:.1f}s old, metrics {}".format(
            e2_node_id, age, entry.get("metrics", {})))

    def ran_evidence(self, e2_node_id):
        with self.nodes_lock:
            caps = self.node_caps.get(e2_node_id) or {}
            gnb = caps.get("gnb")
            siblings = sorted(n for n, c in self.node_caps.items() if gnb and c.get("gnb") == gnb and n != e2_node_id)
            roles = {n: self.node_caps[n].get("role") for n in siblings}
        now = time.time()
        with self.metrics_lock:
            entry = self.cell_metrics.get(e2_node_id)
            evidence = {}
            if entry:
                evidence.update({
                    "metrics": dict(entry.get("metrics", {})),
                    "report_age_seconds": round(now - entry["updated_at"], 1),
                    "indication_count": entry.get("indication_count", 0),
                })
            for node_id in siblings:
                other = self.cell_metrics.get(node_id)
                if other:
                    evidence.setdefault("same_gnb", {})[node_id] = {
                        "role": roles.get(node_id),
                        "metrics": dict(other.get("metrics", {})),
                        "report_age_seconds": round(now - other["updated_at"], 1),
                    }
        ues = [ue["ue"]["key"] for slot, node_id, ue, age in self.fresh_ues(now)
               if node_id == e2_node_id or node_id in siblings]
        if ues:
            evidence["ues_reported"] = sorted(set(ues))
        return evidence

    def kpm_indication_handler(self, e2_agent_id, subscription_id, indication_hdr, indication_msg):
        self.indication_count += 1
        try:
            metrics, granularity = self.parse_kpm_indication(indication_msg)
        except Exception as e:
            log.error("[KPM] indication #{} from {} - decode failed: {}: {}".format(
                self.indication_count, e2_agent_id, type(e).__name__, e))
            return

        with self.metrics_lock:
            if e2_agent_id not in self.kpm_subscribed:
                return
            entry = self.cell_metrics.setdefault(e2_agent_id, {})
            entry["metrics"] = metrics
            entry["granularity_ms"] = granularity
            entry["updated_at"] = time.time()
            entry["subscription_id"] = subscription_id
            entry["indication_count"] = entry.get("indication_count", 0) + 1
            st = self.subscription_state.get(e2_agent_id)
            if st is not None:
                st["failures"] = 0

        log.info("[KPM] indication #{} from {} sub={} {}".format(
            self.indication_count, e2_agent_id, subscription_id,
            " ".join("{}={}".format(k, v) for k, v in sorted(metrics.items())) or "(no metrics)"))

    def parse_kpm_indication(self, indication_msg):
        if not isinstance(indication_msg, dict):
            raise ValueError("unexpected indication type {}".format(type(indication_msg).__name__))

        fmt = indication_msg.get("indicationMessage-formats")
        body = fmt[1] if isinstance(fmt, (tuple, list)) and len(fmt) > 1 else {}

        names = []
        for info in body.get("measInfoList") or []:
            mt = info.get("measType")
            names.append(mt[1] if isinstance(mt, (tuple, list)) and len(mt) > 1 else str(mt))

        values = []
        for data_item in body.get("measData") or []:
            for rec in data_item.get("measRecord") or []:
                values.append(rec[1] if isinstance(rec, (tuple, list)) and len(rec) > 1 else rec)

        metrics = {}
        for i, name in enumerate(names):
            metrics[name] = values[i] if i < len(values) else None

        return metrics, body.get("granulPeriod")

    def register_http_endpoints(self):
        h = self.rest_server.handler
        h.add_handler(h, "GET", "cells", "/ric/v1/cells", self.http_cells)
        h.add_handler(h, "GET", "subscriptions", "/ric/v1/subscriptions", self.http_subscriptions)
        h.add_handler(h, "GET", "xapphealth", "/ric/v1/xapp/health", self.http_health)
        h.add_handler(h, "GET", "e2nodes", "/ric/v1/e2nodes", self.http_nodes)
        h.add_handler(h, "GET", "ues", "/ric/v1/ues", self.http_ues)

    def _json_response(self, obj):
        resp = ricrest.initResponse()
        resp["payload"] = json.dumps(finite(obj), indent=2, default=str, allow_nan=False)
        return resp

    def shutdown(self):
        self.is_active = False
        if self.worker_thread is not None and self.worker_thread is not threading.current_thread():
            self.worker_thread.join(timeout=15)
        for subscription_id in sorted(self.pending_deletes):
            try:
                self.delete_subscription(subscription_id)
            except Exception as e:
                log.warning("[KPM] delete of {} at shutdown failed: {}".format(subscription_id, e))
        super(HandoverXapp, self).shutdown()

    def http_cells(self, name, path, data, ctype):
        now = time.time()
        with self.nodes_lock:
            caps = dict(self.node_caps)
        with self.metrics_lock:
            out = []
            for node_id, e in self.cell_metrics.items():
                c = caps.get(node_id) or {}
                out.append({
                    "e2_node_id": node_id,
                    "role": c.get("role"),
                    "gnb": c.get("gnb"),
                    "metrics": e.get("metrics", {}),
                    "granularity_ms": e.get("granularity_ms"),
                    "indication_count": e.get("indication_count", 0),
                    "age_seconds": round(now - e["updated_at"], 1) if e.get("updated_at") else None,
                })
        return self._json_response(out)

    def http_ues(self, name, path, data, ctype):
        with self.nodes_lock:
            caps = dict(self.node_caps)
        out = []
        for slot, node_id, ue, age in sorted(self.fresh_ues(), key=lambda x: (x[1], x[2]["ue"]["key"])):
            c = caps.get(node_id) or {}
            item = {"e2_node_id": node_id, "role": c.get("role"), "gnb": c.get("gnb"), "subscription": slot}
            item.update({k: v for k, v in ue["ue"].items() if k != "key"})
            item["ue"] = ue["ue"]["key"]
            item["metrics"] = ue["metrics"]
            item["age_seconds"] = round(age, 1)
            out.append(item)
        plan = {k: v for k, v in self.ue_plan.items() if k != "condition"}
        if self.ue_plan.get("style") == 4:
            plan["condition"] = KPM_UE_CONDITION
        return self._json_response({"plan": plan, "ues": out})

    def http_subscriptions(self, name, path, data, ctype):
        with self.metrics_lock:
            state = {k: dict(v) for k, v in self.subscription_state.items()}
        return self._json_response({
            "subscribed_nodes": sorted(n for n, s in state.items() if s.get("state") == "active"),
            "subscriptions": state,
            "total_indications": self.indication_count,
            "kpm_enabled": KPM_SUBSCRIBE,
        })

    def http_nodes(self, name, path, data, ctype):
        with self.nodes_lock:
            caps = {k: dict(v) for k, v in self.node_caps.items()}
        for c in caps.values():
            c["can_handover"] = e2_nodes.can_handover(c)
        return self._json_response(caps)

    def http_health(self, name, path, data, ctype):
        now = time.time()
        with self.metrics_lock:
            fresh = [n for n, e in self.cell_metrics.items()
                     if e.get("updated_at") and now - e["updated_at"] < 3 * (KPM_REPORT_PERIOD_MS / 1000.0)]
            active = sorted(n for n, s in self.subscription_state.items()
                            if s.get("state") == "active" and self.is_cell_slot(n))
            ue_active = sorted(n for n, s in self.subscription_state.items()
                               if s.get("state") == "active" and not self.is_cell_slot(n))
            failed = sorted(n for n, s in self.subscription_state.items() if s.get("state") == "failed")
        return self._json_response({
            "status": "healthy",
            "policy_type_id": self.policy_type_id,
            "kpm_enabled": KPM_SUBSCRIBE,
            "subscribed_nodes": active,
            "ue_subscriptions": ue_active,
            "failed_subscriptions": failed,
            "nodes_reporting": fresh,
            "ues_reporting": len({(u[1], u[2]["ue"]["key"]) for u in self.fresh_ues(now)}),
            "total_indications": self.indication_count,
            "registration": dict(self.registration),
        })

    def node_signature(self, node):
        funcs = sorted((f.get("ranFunctionId"), f.get("ranFunctionOid"), f.get("ranFunctionRevision"),
                        f.get("ranFunctionDefinition")) for f in e2_nodes.ran_functions(node))
        return "{}|{}".format(node.get("statusUpdateTimeStamp"), hash(tuple(funcs)))

    def refresh_nodes(self):
        known, connected = self.e2_nodes()
        current = set(connected)
        caps_by_name = {}
        for node_id in sorted(current):
            try:
                r = requests.get("{}/v1/nodeb/{}".format(E2MGR_URI, node_id), timeout=5)
                r.raise_for_status()
                node = r.json()
                signature = self.node_signature(node)
                with self.nodes_lock:
                    cached = self.node_caps.get(node_id)
                    if cached is not None and self.node_stamps.get(node_id) == signature:
                        caps_by_name[node_id] = cached
                        continue
                caps = e2_nodes.capabilities(node)
            except Exception as e:
                with self.nodes_lock:
                    cached = self.node_caps.get(node_id)
                if cached is not None:
                    caps_by_name[node_id] = cached
                log.warning("[E2] cannot read node {} from the E2 Manager ({}: {}){}".format(
                    node_id, type(e).__name__, e, " - using cached capabilities" if cached else " - skipped"))
                continue
            for err in caps["errors"]:
                log.warning("[E2] {}: {}".format(node_id, err))
            caps["signature"] = signature
            with self.nodes_lock:
                self.node_caps[node_id] = caps
                self.node_stamps[node_id] = signature
            caps_by_name[node_id] = caps
            log.info("[E2] node {} role={} gnb={} kpm={} rc_control={} ccc={} handover={}".format(
                node_id, caps["role"], caps["gnb"],
                (caps["kpm"] or {}).get("ran_function_id"),
                (caps["rc"] or {}).get("control"),
                (caps["ccc"] or {}).get("ran_function_id"),
                e2_nodes.can_handover(caps)))
        with self.nodes_lock:
            for node_id in list(self.node_caps):
                if node_id not in known:
                    self.node_caps.pop(node_id, None)
                    self.node_stamps.pop(node_id, None)
        return known, current, caps_by_name

    def backoff_s(self, failures):
        return min(30.0 * (2 ** max(failures - 1, 0)), KPM_RETRY_MAX_S)

    def forget_subscription(self, node_id, reason, failed=False):
        with self.metrics_lock:
            old = dict(self.subscription_state.get(node_id) or {})
            self.kpm_subscribed.discard(node_id)
            self.cell_metrics.pop(node_id, None)
            self.ue_metrics.pop(node_id, None)
            subscription_id = old.get("subscription_id")
            if subscription_id:
                self.sub_owner.pop(subscription_id, None)
            if failed:
                failures = old.get("failures", 0) + 1
                self.subscription_state[node_id] = {
                    "state": "failed", "role": old.get("role"), "style": old.get("style"),
                    "metrics": old.get("metrics"), "signature": old.get("signature"),
                    "cause": reason, "failures": failures, "retry_at": time.time() + self.backoff_s(failures)}
            else:
                self.subscription_state.pop(node_id, None)
        if old:
            log.warning("[KPM] {}: dropping subscription {} ({})".format(node_id, subscription_id or "-", reason))
        if subscription_id and old.get("state") in ("pending", "active"):
            self.forget_feed(subscription_id)
            self.delete_subscription(subscription_id)

    def delete_subscription(self, subscription_id):
        try:
            status = self.close_e2_feed(subscription_id)
        except Exception as e:
            status = "{}: {}".format(type(e).__name__, e)
        if status in (200, 204, 404):
            self.pending_deletes.discard(subscription_id)
            return True
        self.pending_deletes.add(subscription_id)
        log.warning("[KPM] could not delete subscription {} at the Subscription Manager ({}) - will retry".format(
            subscription_id, status))
        return False

    def kpm_watchdog(self, now):
        pending_limit = max(60.0, 3 * KPM_REPORT_PERIOD_MS / 1000.0)
        silent_limit = max(PREFLIGHT_MAX_AGE_S, 3 * KPM_REPORT_PERIOD_MS / 1000.0, 60.0)
        expired = []
        with self.metrics_lock:
            for node_id, st in self.subscription_state.items():
                if st.get("state") == "pending" and now - st.get("subscribed_at", now) > pending_limit:
                    expired.append((node_id, "no answer from the Subscription Manager in {:.0f}s".format(pending_limit)))
                elif st.get("state") == "active" and self.is_cell_slot(node_id):
                    last = (self.cell_metrics.get(node_id) or {}).get("updated_at") or st.get("active_at", now)
                    if now - last > silent_limit:
                        expired.append((node_id, "no RIC Indication for {:.0f}s".format(now - last)))
            silent_nodes = {n for n, r in expired if self.is_cell_slot(n) and r.startswith("no RIC Indication")}
            for slot, st in self.subscription_state.items():
                if (not self.is_cell_slot(slot) and self.slot_node(slot) in silent_nodes
                        and st.get("state") in ("pending", "active")):
                    expired.append((slot, "cell reports from {} stopped, so its E2 subscriptions are "
                                          "renewed together".format(self.slot_node(slot))))
        for node_id, reason in expired:
            self.forget_subscription(node_id, reason, failed=True)

    def try_kpm_subscribe(self):
        if not KPM_SUBSCRIBE:
            log.info("[KPM] subscription disabled (set KPM_SUBSCRIBE=true to enable)")
            return

        try:
            known, current, caps_by_name = self.refresh_nodes()
        except Exception as e:
            log.error("[KPM] cannot reach E2 Manager: {}".format(e))
            return

        with self.metrics_lock:
            tracked = {n: dict(s) for n, s in self.subscription_state.items()}
            tracked_ids = set(tracked) | set(self.kpm_subscribed)
        for slot in sorted(tracked_ids):
            if self.slot_node(slot) not in current:
                self.forget_subscription(slot, "node no longer CONNECTED")
        for slot, st in sorted(tracked.items()):
            node_id = self.slot_node(slot)
            caps = caps_by_name.get(node_id)
            if node_id in current and caps is not None and st.get("signature") and st["signature"] != caps.get("signature"):
                self.forget_subscription(slot, "node re-ran E2 Setup or changed its RAN functions")

        for subscription_id in sorted(self.pending_deletes):
            self.delete_subscription(subscription_id)

        now = time.time()
        self.kpm_watchdog(now)
        with self.metrics_lock:
            orphans = [(k, v) for k, v in self.pending_outcomes.items() if now - v[3] > 300]
            for sid, _ in orphans:
                self.pending_outcomes.pop(sid, None)
        for sid, v in orphans:
            if not v[1]:
                log.warning("[KPM] subscription {} was accepted but never claimed - deleting it".format(sid))
                self.forget_feed(sid)
                self.delete_subscription(sid)

        if not current:
            if self.waiting_for_nodes is not True:
                log.info("[KPM] no CONNECTED E2 node yet - will retry every 30s until one appears")
                self.waiting_for_nodes = True
            return
        self.waiting_for_nodes = False

        for node_id in sorted(current):
            caps = caps_by_name.get(node_id)
            if caps is None:
                continue
            self.subscribe_cell(node_id, caps, now)
            if caps.get("kpm"):
                self.subscribe_ues(node_id, caps, now)

        with self.metrics_lock:
            for entry in self.ue_metrics.values():
                limit = max(3 * KPM_REPORT_PERIOD_MS / 1000.0, 30.0)
                entry["ues"] = {k: v for k, v in (entry.get("ues") or {}).items() if now - v["updated_at"] <= limit}

    def slot_ready(self, slot, now):
        with self.metrics_lock:
            state = dict(self.subscription_state.get(slot) or {})
            busy = slot in self.kpm_subscribed
        if busy or state.get("state") == "skipped":
            return None
        if state.get("state") == "failed" and now < (state.get("retry_at") or 0):
            return None
        return state

    def mark_skipped(self, slot, caps, reason, style):
        with self.metrics_lock:
            self.subscription_state[slot] = {"state": "skipped", "role": caps["role"], "style": style,
                                             "signature": caps.get("signature"), "reason": reason}

    def subscribe_cell(self, node_id, caps, now):
        state = self.slot_ready(node_id, now)
        if state is None:
            return
        if not caps.get("kpm"):
            self.mark_skipped(node_id, caps, "no E2SM-KPM RAN function", 1)
            log.info("[KPM] {} offers no E2SM-KPM - not subscribing".format(node_id))
            return
        metrics, missing = e2_nodes.kpm_metrics_for(caps, KPM_METRICS_BY_ROLE)
        if missing:
            log.warning("[KPM] {} ({}) does not offer {} in report style 1 - leaving them out".format(
                node_id, caps["role"], missing))
        if not metrics:
            self.mark_skipped(node_id, caps, "none of the configured metrics for role {} is offered".format(
                caps["role"]), 1)
            log.info("[KPM] {} ({}): nothing to subscribe to".format(node_id, caps["role"]))
            return
        self.subscribe_slot(node_id, node_id, caps, 1, metrics, state, now,
                            lambda: self.load_monitor.start_cell_report(
                                node_id, KPM_REPORT_PERIOD_MS, metrics, KPM_GRANULARITY_MS,
                                self.kpm_indication_handler))

    def subscribe_ues(self, node_id, caps, now):
        plan = self.ue_plan
        if not plan.get("enabled") or not e2_nodes.kpm_offers_style(caps, plan["style"]):
            return
        style = plan["style"]
        for slot, single_ue_id in self.ue_slots(node_id):
            state = self.slot_ready(slot, now)
            if state is None:
                continue
            metrics, missing = e2_nodes.kpm_offered(caps, plan["metrics"], style)
            if missing:
                log.warning("[KPM-UE] {} ({}) does not offer {} in report style {} - leaving them out".format(
                    node_id, caps["role"], missing, style))
            if not metrics:
                self.mark_skipped(slot, caps, "none of KPM_METRICS_UE is offered in style {}".format(style), style)
                log.info("[KPM-UE] {} ({}): none of {} offered in style {}".format(
                    node_id, caps["role"], plan["metrics"], style))
                continue
            handler = self.make_ue_handler(slot, single_ue_id)
            if style == 2:
                call = lambda: self.load_monitor.start_ue_report(
                    node_id, KPM_REPORT_PERIOD_MS, single_ue_id, metrics, KPM_GRANULARITY_MS, handler)
            elif style == 3:
                call = lambda: self.load_monitor.start_condition_report(
                    node_id, KPM_REPORT_PERIOD_MS, kpm_ue.style3_conditions(), metrics, KPM_GRANULARITY_MS, handler)
            elif style == 4:
                call = lambda: self.load_monitor.start_matched_ue_report(
                    node_id, KPM_REPORT_PERIOD_MS, kpm_ue.style4_conditions(plan["condition"]), metrics,
                    KPM_GRANULARITY_MS, handler)
            else:
                call = lambda: self.load_monitor.start_ue_list_report(
                    node_id, KPM_REPORT_PERIOD_MS, plan["ue_ids"], metrics, KPM_GRANULARITY_MS, handler)
            self.subscribe_slot(slot, node_id, caps, style, metrics, state, now, call)

    def subscribe_slot(self, slot, node_id, caps, style, metrics, state, now, call):
        tag = "[KPM]" if style == 1 else "[KPM-UE]"
        func_id = caps["kpm"]["ran_function_id"]
        log.info("{} subscribing to {} ({}) style={} func={} period={}ms metrics={}".format(
            tag, slot, caps["role"], style, func_id, KPM_REPORT_PERIOD_MS, metrics))
        with self.metrics_lock:
            self.kpm_subscribed.add(slot)
            self.subscription_state[slot] = {
                "state": "pending", "role": caps["role"], "style": style, "ran_function_id": func_id,
                "report_period_ms": KPM_REPORT_PERIOD_MS, "metrics": metrics,
                "signature": caps.get("signature"), "subscribed_at": now,
                "failures": state.get("failures", 0)}
        try:
            self.load_monitor.bind_function_id(func_id)
            subscription_id = call()
            if subscription_id is None:
                raise RuntimeError("the Subscription Manager returned no subscription id")
        except Exception as e:
            failures = state.get("failures", 0) + 1
            delay = self.backoff_s(failures)
            with self.metrics_lock:
                self.kpm_subscribed.discard(slot)
                self.subscription_state[slot] = {
                    "state": "failed", "role": caps["role"], "style": style, "metrics": metrics,
                    "signature": caps.get("signature"),
                    "cause": "{}: {}".format(type(e).__name__, e), "failures": failures,
                    "retry_at": time.time() + delay}
            log.error("{} subscribe FAILED for {}: {}: {} - retry in {:.0f}s".format(
                tag, slot, type(e).__name__, e, delay))
            return
        with self.metrics_lock:
            self.sub_owner[subscription_id] = slot
            st = self.subscription_state.get(slot)
            if st is not None and st.get("state") == "pending":
                st["subscription_id"] = subscription_id
            early = self.pending_outcomes.pop(subscription_id, None)
        log.info("{} subscription request for {} accepted by the Subscription Manager: {}".format(
            tag, slot, subscription_id))
        if early is not None:
            self.on_feed_outcome(subscription_id, *early[:3])

    def connected_e2_nodes(self):
        return self.e2_nodes()[1]

    def e2_nodes(self):
        r = requests.get("{}/v1/nodeb/states".format(E2MGR_URI), timeout=5)
        r.raise_for_status()
        nodes = r.json()
        known = {n["inventoryName"] for n in nodes}
        connected = [n["inventoryName"] for n in nodes
                     if n.get("connectionStatus", "").upper() == "CONNECTED"]
        return known, connected

    def resolve_ran_function_id(self, e2_node_id, oid=E2SM_RC_OID, label="E2SM-RC"):
        if RAN_FUNC_ID_OVERRIDE and oid == E2SM_RC_OID:
            fid = int(RAN_FUNC_ID_OVERRIDE)
            log.info("[E2] RAN function id {} forced by RAN_FUNC_ID env".format(fid))
            return fid

        r = requests.get("{}/v1/nodeb/{}".format(E2MGR_URI, e2_node_id), timeout=5)
        r.raise_for_status()
        node = r.json()

        func = e2_nodes._find_function(node, oid)
        if func is not None:
            fid = int(func["ranFunctionId"])
            log.info("[E2] discovered {} (OID {}) as RAN function id {} on {}".format(label, oid, fid, e2_node_id))
            return fid

        raise RuntimeError(
            "{} (OID {}) not advertised by {} - RAN functions seen: {}".format(
                label, oid, e2_node_id, [f.get("ranFunctionId") for f in e2_nodes.ran_functions(node)]))

    def rc_function_id(self, e2_node_id):
        if RAN_FUNC_ID_OVERRIDE:
            return self.resolve_ran_function_id(e2_node_id)
        with self.nodes_lock:
            caps = self.node_caps.get(e2_node_id)
        if caps and caps.get("rc"):
            fid = caps["rc"]["ran_function_id"]
            log.info("[E2] E2SM-RC is RAN function id {} on {}".format(fid, e2_node_id))
            return fid
        return self.resolve_ran_function_id(e2_node_id)

    def current_node_caps(self):
        try:
            known, current, caps_by_name = self.refresh_nodes()
        except requests.RequestException as e:
            raise RuntimeError(
                "cannot reach the E2 Manager at {} ({}: {}) - the RIC platform itself may be "
                "unhealthy".format(E2MGR_URI, type(e).__name__, e))
        return known, current, caps_by_name

    def check_explicit_node(self, e2_node_id):
        try:
            known, current, caps_by_name = self.current_node_caps()
        except RuntimeError as e:
            log.warning("[E2] cannot check the role of {}: {} - leaving it to the pre-flight check".format(e2_node_id, e))
            return
        try:
            e2_nodes.check_handover_node(caps_by_name, e2_node_id)
        except LookupError as e:
            raise RuntimeError(str(e))

    def resolve_source_gnb(self):
        known, current, caps_by_name = self.current_node_caps()
        if not current:
            r = requests.get("{}/v1/nodeb/states".format(E2MGR_URI), timeout=5)
            states = ", ".join("{}={}".format(n.get("inventoryName"), n.get("connectionStatus"))
                               for n in r.json()) or "none registered"
            raise RuntimeError(
                "no CONNECTED E2 node to send the handover to. E2 Manager reports: {}. "
                "Start the source gNB, or set e2_node_id in the policy".format(states))
        try:
            node_id = e2_nodes.select_handover_node(caps_by_name, current)
        except LookupError as e:
            if RAN_FUNC_ID_OVERRIDE and len(current) == 1:
                node_id = next(iter(current))
                log.warning("[E2] {} - RAN_FUNC_ID is forced, so using the only CONNECTED node {}".format(e, node_id))
            else:
                raise RuntimeError(str(e))
        others = sorted(current - {node_id})
        log.info("[E2] source gNB for the handover: {}{}".format(
            node_id, " (ignoring {} - no handover control)".format(others) if others else ""))
        return node_id

    def ensure_registered(self):
        if not XAPP_REGISTER:
            self.registration = {"state": "disabled"}
            return
        try:
            with open(XAPP_DESCRIPTOR) as f:
                descriptor = json.load(f)
            name = descriptor.get("xapp_name", "handover-xapp")
            r = requests.get("{}/ric/v1/xapps".format(APPMGR_URI), timeout=5)
            r.raise_for_status()
            if any(x.get("name") == name for x in r.json() or []):
                if self.registration.get("state") != "registered":
                    log.info("[REG] App Manager lists {} - routes to this xApp exist".format(name))
                self.registration = {"state": "registered", "checked_at": time.time()}
                return
            if not (XAPP_HTTP_ENDPOINT and XAPP_RMR_ENDPOINT):
                self.registration = {"state": "missing",
                                     "reason": "set XAPP_HTTP_ENDPOINT and XAPP_RMR_ENDPOINT to self-register"}
                log.error("[REG] App Manager does not list {} and self-registration is not configured - "
                          "A1 policies and E2 subscriptions will not be routed here".format(name))
                return
            body = {
                "appName": name,
                "appVersion": descriptor.get("version", "1.0.0"),
                "configPath": "",
                "appInstanceName": name,
                "httpEndpoint": XAPP_HTTP_ENDPOINT,
                "rmrEndpoint": XAPP_RMR_ENDPOINT,
                "config": json.dumps(descriptor),
            }
            r = requests.post("{}/ric/v1/register".format(APPMGR_URI), json=body, timeout=10)
            if r.status_code in (200, 201):
                self.registration = {"state": "registered", "registered_at": time.time()}
                with self.metrics_lock:
                    for st in self.subscription_state.values():
                        if st.get("state") == "failed":
                            st["retry_at"] = 0
                log.warning("[REG] App Manager had lost {} - registered again (HTTP {})".format(name, r.status_code))
            else:
                self.registration = {"state": "error", "reason": "HTTP {}: {}".format(r.status_code, r.text[:200])}
                log.error("[REG] registration of {} failed: HTTP {} {}".format(name, r.status_code, r.text[:200]))
        except Exception as e:
            self.registration = {"state": "error", "reason": "{}: {}".format(type(e).__name__, e)}
            log.error("[REG] registration check failed: {}: {}".format(type(e).__name__, e))

    @XappCore.launch_main
    def start(self):
        log.info("Handover xApp running: waiting for A1 policy (type {}) ...".format(self.policy_type_id))
        ticks = 0
        while self.is_active:
            if ticks % 30 == 0:
                self.ensure_registered()
            if KPM_SUBSCRIBE and ticks % 30 == 0:
                try:
                    self.try_kpm_subscribe()
                except Exception as e:
                    log.error("[KPM] subscription poll failed: {}: {}".format(type(e).__name__, e))
            ticks += 1
            time.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=str, default=os.getenv("CONFIG_FILE", ""))
    parser.add_argument("--http_server_port", type=int, default=8090)
    parser.add_argument("--rmr_port", type=int, default=4560)
    parser.add_argument("--policy_type_id", type=int, default=int(os.getenv("POLICY_TYPE_ID", DEFAULT_POLICY_TYPE_ID)))
    args = parser.parse_args()

    xapp = HandoverXapp(args.config, args.http_server_port, args.rmr_port, args.policy_type_id)
    signal.signal(signal.SIGTERM, xapp.on_signal)
    signal.signal(signal.SIGINT, xapp.on_signal)
    xapp.start()
