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
import os
import signal
import sys
import threading
import time

import logging

import requests

import ricxappframe.xapp_rest as ricrest

from lib.xapp_core import XappCore

A1_POLICY_REQ = 20010
A1_POLICY_RESP = 20011
RIC_CONTROL_ACK = 12041
RIC_CONTROL_FAILURE = 12042

DEFAULT_POLICY_TYPE_ID = 20100
E2MGR_URI = os.getenv("E2MGR_URI", "http://service-ricplt-e2mgr-http.ricplt:3800")
E2SM_RC_OID = "1.3.6.1.4.1.53148.1.1.2.3"
E2SM_KPM_OID = "1.3.6.1.4.1.53148.1.2.2.2"
RAN_FUNC_ID_OVERRIDE = os.getenv("RAN_FUNC_ID")

KPM_SUBSCRIBE = os.getenv("KPM_SUBSCRIBE", "false").lower() == "true"
KPM_REPORT_PERIOD_MS = int(os.getenv("KPM_REPORT_PERIOD_MS", "10000"))
KPM_GRANULARITY_MS = int(os.getenv("KPM_GRANULARITY_MS", "10000"))
KPM_METRICS = [m for m in os.getenv(
    "KPM_METRICS", "RRC.ConnMean,RRC.ConnMax,RRC.ConnEstabAtt").split(",") if m]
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
        self.subscription_state = {}
        self.metrics_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending_controls = {}
        self.node_locks = {}
        self.send_lock = threading.Lock()
        self.waiting_for_nodes = None
        self.register_http_endpoints()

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

        with self.pending_lock:
            entry = self.pending_controls.get(e2_node_id)
            if entry is None and len(self.pending_controls) == 1:
                e2_node_id, entry = next(iter(self.pending_controls.items()))
            if entry is not None:
                entry["outcome"] = outcome

        if entry is None:
            log.warning("[E2] RIC Control {} for meid '{}' with no handover waiting - ignoring".format(
                outcome, e2_node_id))
            return

        log.info("[E2] RIC Control {} from {}".format(outcome, e2_node_id))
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
        self.push_rmr("", json.dumps(resp).encode(), A1_POLICY_RESP)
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

        e2_node_id = p.get("e2_node_id") or self.resolve_source_gnb()

        with self.node_lock(e2_node_id):
            self.preflight(e2_node_id)
            self.handover_ctrl.bind_function_id(self.resolve_ran_function_id(e2_node_id))

            event = threading.Event()
            with self.pending_lock:
                self.pending_controls[e2_node_id] = {"event": event, "outcome": None}

            log.info("[E2] control handover: e2_node={} ue(amf_ue_ngap_id)={} f1ap_id={} plmn={} target_nci=0x{:x}".format(
                e2_node_id, amf_ue_ngap_id, gnb_cu_ue_f1ap_id, plmn, target_nr_cell_id))
            try:
                if not self.handover_ctrl.order_ue_handover(
                        e2_node_id, amf_ue_ngap_id, gnb_cu_ue_f1ap_id, plmn, target_nr_cell_id):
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
        with self.metrics_lock:
            entry = self.cell_metrics.get(e2_node_id)
            if not entry:
                return None
            return {
                "metrics": dict(entry.get("metrics", {})),
                "report_age_seconds": round(time.time() - entry["updated_at"], 1),
                "indication_count": entry.get("indication_count", 0),
            }

    def kpm_indication_handler(self, e2_agent_id, subscription_id, indication_hdr, indication_msg):
        self.indication_count += 1
        try:
            metrics, granularity = self.parse_kpm_indication(indication_msg)
        except Exception as e:
            log.error("[KPM] indication #{} from {} - decode failed: {}: {}".format(
                self.indication_count, e2_agent_id, type(e).__name__, e))
            return

        with self.metrics_lock:
            entry = self.cell_metrics.setdefault(e2_agent_id, {})
            entry["metrics"] = metrics
            entry["granularity_ms"] = granularity
            entry["updated_at"] = time.time()
            entry["subscription_id"] = subscription_id
            entry["indication_count"] = entry.get("indication_count", 0) + 1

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

    def _json_response(self, obj):
        resp = ricrest.initResponse()
        resp["payload"] = json.dumps(obj, indent=2, default=str)
        return resp

    def http_cells(self, name, path, data, ctype):
        now = time.time()
        with self.metrics_lock:
            out = []
            for node_id, e in self.cell_metrics.items():
                out.append({
                    "e2_node_id": node_id,
                    "metrics": e.get("metrics", {}),
                    "granularity_ms": e.get("granularity_ms"),
                    "indication_count": e.get("indication_count", 0),
                    "age_seconds": round(now - e["updated_at"], 1) if e.get("updated_at") else None,
                })
        return self._json_response(out)

    def http_subscriptions(self, name, path, data, ctype):
        with self.metrics_lock:
            state = dict(self.subscription_state)
        return self._json_response({
            "subscribed_nodes": sorted(self.kpm_subscribed),
            "subscriptions": state,
            "total_indications": self.indication_count,
            "kpm_enabled": KPM_SUBSCRIBE,
        })

    def http_health(self, name, path, data, ctype):
        now = time.time()
        with self.metrics_lock:
            fresh = [n for n, e in self.cell_metrics.items()
                     if e.get("updated_at") and now - e["updated_at"] < 3 * (KPM_REPORT_PERIOD_MS / 1000.0)]
        return self._json_response({
            "status": "healthy",
            "policy_type_id": self.policy_type_id,
            "kpm_enabled": KPM_SUBSCRIBE,
            "subscribed_nodes": sorted(self.kpm_subscribed),
            "nodes_reporting": fresh,
            "total_indications": self.indication_count,
        })

    def try_kpm_subscribe(self):
        if not KPM_SUBSCRIBE:
            log.info("[KPM] subscription disabled (set KPM_SUBSCRIBE=true to enable)")
            return

        try:
            nodes = self.connected_e2_nodes()
        except Exception as e:
            log.error("[KPM] cannot reach E2 Manager: {}".format(e))
            return

        current = set(nodes)
        dropped = self.kpm_subscribed - current
        if dropped:
            log.warning("[KPM] nodes no longer connected, clearing subscription state: {}".format(sorted(dropped)))
            self.kpm_subscribed -= dropped
            with self.metrics_lock:
                for node_id in dropped:
                    self.cell_metrics.pop(node_id, None)
                    self.subscription_state.pop(node_id, None)

        if not current:
            if self.waiting_for_nodes is not True:
                log.info("[KPM] no CONNECTED E2 node yet - will retry every 30s until one appears")
                self.waiting_for_nodes = True
            return
        self.waiting_for_nodes = False

        for node_id in sorted(current):
            if node_id in self.kpm_subscribed:
                continue
            try:
                func_id = self.resolve_ran_function_id(node_id, E2SM_KPM_OID, "E2SM-KPM")
                self.load_monitor.bind_function_id(func_id)
                log.info("[KPM] subscribing to {} func={} period={}ms metrics={}".format(
                    node_id, func_id, KPM_REPORT_PERIOD_MS, KPM_METRICS))
                self.load_monitor.start_cell_report(
                    node_id, KPM_REPORT_PERIOD_MS, KPM_METRICS, KPM_GRANULARITY_MS,
                    self.kpm_indication_handler)
                self.kpm_subscribed.add(node_id)
                with self.metrics_lock:
                    self.subscription_state[node_id] = {
                        "ran_function_id": func_id,
                        "report_period_ms": KPM_REPORT_PERIOD_MS,
                        "metrics": KPM_METRICS,
                        "subscribed_at": time.time(),
                    }
                log.info("[KPM] subscribe call returned for {}".format(node_id))
            except Exception as e:
                log.error("[KPM] subscribe FAILED for {}: {}: {}".format(node_id, type(e).__name__, e))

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

        funcs = []
        for key in ("gnb", "enb", "ng_eNB", "en_gNB"):
            funcs = (node.get(key) or {}).get("ranFunctions") or funcs
            if funcs:
                break

        advertised = []
        for f in funcs:
            fid = f.get("ranFunctionId")
            definition = f.get("ranFunctionDefinition", "")
            try:
                raw = bytes.fromhex(definition)
            except (ValueError, TypeError):
                raw = definition.encode() if isinstance(definition, str) else b""
            advertised.append(fid)
            if oid.encode() in raw:
                log.info("[E2] discovered {} (OID {}) as RAN function id {} on {}".format(
                    label, oid, fid, e2_node_id))
                return int(fid)

        raise RuntimeError(
            "{} (OID {}) not advertised by {} - RAN functions seen: {}".format(
                label, oid, e2_node_id, advertised))

    def resolve_source_gnb(self):
        r = requests.get("{}/v1/nodeb/states".format(E2MGR_URI), timeout=5)
        r.raise_for_status()
        nodebs = r.json()
        connected = [n["inventoryName"] for n in nodebs
                     if n.get("connectionStatus", "").upper() == "CONNECTED"]
        if not connected:
            states = ", ".join("{}={}".format(n.get("inventoryName"), n.get("connectionStatus"))
                               for n in nodebs) or "none registered"
            raise RuntimeError(
                "no CONNECTED E2 node to send the handover to. E2 Manager reports: {}. "
                "Start the source gNB, or set e2_node_id in the policy".format(states))
        if len(connected) > 1:
            raise RuntimeError(
                "multiple CONNECTED E2 nodes {} - policy must set e2_node_id to the source "
                "gNB".format(sorted(connected)))
        node_id = connected[0]
        log.info("[E2] single connected E2 node, using as source gNB: {}".format(node_id))
        return node_id

    @XappCore.launch_main
    def start(self):
        log.info("Handover xApp running: waiting for A1 policy (type {}) ...".format(self.policy_type_id))
        ticks = 0
        while self.is_active:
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
