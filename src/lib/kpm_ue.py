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

UE_STYLES = (2, 3, 4, 5)
STYLES_NEEDING_UE_IDS = (2, 5)

TEST_TYPES = ("gBR", "aMBR", "isStat", "isCatM", "rSRP", "rSRQ", "ul-rSRP", "cQI", "fiveQI", "qCI", "sNSSAI")
TEST_EXPRESSIONS = ("equal", "greaterthan", "lessthan", "contains", "present")


def parse_test_condition(text):
    parts = [p.strip() for p in (text or "").split(":")]
    if not parts or parts[0] not in TEST_TYPES:
        raise ValueError("test condition '{}': type must be one of {}".format(text, ", ".join(TEST_TYPES)))
    cond = {"testType": (parts[0], "true")}
    if len(parts) > 1 and parts[1]:
        if parts[1] not in TEST_EXPRESSIONS:
            raise ValueError("test condition '{}': expression must be one of {}".format(
                text, ", ".join(TEST_EXPRESSIONS)))
        cond["testExpr"] = parts[1]
    if len(parts) > 2 and parts[2]:
        cond["testValue"] = ("valueInt", int(parts[2]))
    if len(parts) > 3:
        raise ValueError("test condition '{}': use type[:expression[:integer]]".format(text))
    return cond


def style4_conditions(condition):
    return [{"testCondInfo": condition}]


def style3_conditions():
    return [{"matchingCondChoice": ("measLabel", {"noLabel": "true"})}]


def parse_ue_ids(text):
    ids = []
    for part in (text or "").split(","):
        part = part.strip()
        if part:
            value = int(part, 0)
            if not 0 <= value <= 4294967295:
                raise ValueError("gNB-CU-UE-F1AP-ID {} is outside 0..4294967295".format(value))
            ids.append(value)
    return ids


def ue_identity(ue_id):
    kind, fields = ue_id if isinstance(ue_id, (tuple, list)) else (None, {})
    fields = fields or {}
    out = {"type": kind}
    if kind == "gNB-DU-UEID":
        out["gnb_cu_ue_f1ap_id"] = fields.get("gNB-CU-UE-F1AP-ID")
        key = "f1ap:{}".format(out["gnb_cu_ue_f1ap_id"])
    elif kind == "gNB-UEID":
        out["amf_ue_ngap_id"] = fields.get("amf-UE-NGAP-ID")
        f1 = [x.get("gNB-CU-UE-F1AP-ID") for x in fields.get("gNB-CU-UE-F1AP-ID-List") or []]
        if f1:
            out["gnb_cu_ue_f1ap_id"] = f1[0]
        key = "ngap:{}".format(out["amf_ue_ngap_id"])
    elif kind == "gNB-CU-UP-UEID":
        out["gnb_cu_cp_ue_e1ap_id"] = fields.get("gNB-CU-CP-UE-E1AP-ID")
        key = "e1ap:{}".format(out["gnb_cu_cp_ue_e1ap_id"])
    else:
        key = "{}:{}".format(kind, sorted((k, str(v)) for k, v in fields.items()))
    ran_ue_id = fields.get("ran-UEID")
    if isinstance(ran_ue_id, (bytes, bytearray)):
        out["ran_ue_id"] = ran_ue_id.hex()
    if fields.get("cell-RNTI") is not None:
        out["c_rnti"] = fields["cell-RNTI"]
    out["key"] = key
    return out


def du_ue_id(gnb_cu_ue_f1ap_id):
    return ("gNB-DU-UEID", {"gNB-CU-UE-F1AP-ID": gnb_cu_ue_f1ap_id})


def record_value(record):
    if isinstance(record, (tuple, list)) and len(record) == 2:
        kind, value = record
        if kind in ("integer", "real"):
            return value
        return None
    return record


def _names(meas_info_list):
    names = []
    for info in meas_info_list or []:
        mt = info.get("measType")
        names.append(mt[1] if isinstance(mt, (tuple, list)) and len(mt) > 1 else str(mt))
    return names


def _format1_metrics(body):
    names = _names(body.get("measInfoList"))
    data = body.get("measData") or []
    records = (data[-1].get("measRecord") or []) if data else []
    return {name: (record_value(records[i]) if i < len(records) else None) for i, name in enumerate(names)}


def _format2_reports(body):
    data = body.get("measData") or []
    records = list((data[-1].get("measRecord") or []) if data else [])
    conds = []
    for cond in body.get("measCondUEidList") or []:
        mt = cond.get("measType")
        name = mt[1] if isinstance(mt, (tuple, list)) and len(mt) > 1 else str(mt)
        conds.append((name, [ue_identity(item.get("ueID")) for item in cond.get("matchingUEidList") or []]))
    per_ue = sum(len(ues) for _, ues in conds)
    reports = {}
    if len(records) == per_ue and (per_ue != len(conds) or any(not ues for _, ues in conds)):
        pos = 0
        for name, ues in conds:
            for ident in ues:
                reports.setdefault(ident["key"], {"ue": ident, "metrics": {}})["metrics"][name] = record_value(records[pos])
                pos += 1
        return list(reports.values())
    for i, (name, ues) in enumerate(conds):
        value = record_value(records[i]) if i < len(records) else None
        if len(ues) == 1:
            reports.setdefault(ues[0]["key"], {"ue": ues[0], "metrics": {}})["metrics"][name] = value
        else:
            key = "condition:{}".format(i)
            reports[key] = {"ue": {"type": "condition", "key": key, "matching_ues": [u["key"] for u in ues]},
                            "metrics": {name: value}}
    return list(reports.values())


def _format3_reports(body):
    reports = []
    for item in body.get("ueMeasReportList") or []:
        reports.append({"ue": ue_identity(item.get("ueID")), "metrics": _format1_metrics(item.get("measReport") or {})})
    return reports


def parse_ue_indication(indication_msg, single_ue=None):
    fmt = indication_msg.get("indicationMessage-formats") if isinstance(indication_msg, dict) else None
    if not isinstance(fmt, (tuple, list)) or len(fmt) != 2:
        raise ValueError("not an E2SM-KPM indication message")
    kind, body = fmt
    if kind == "indicationMessage-Format1":
        if single_ue is None:
            raise ValueError("format 1 indication on a UE subscription without a UE id")
        reports = [{"ue": ue_identity(single_ue), "metrics": _format1_metrics(body)}]
        granularity = body.get("granulPeriod")
    elif kind == "indicationMessage-Format2":
        reports = _format2_reports(body)
        granularity = body.get("granulPeriod")
    elif kind == "indicationMessage-Format3":
        reports = _format3_reports(body)
        granularity = None
        for item in body.get("ueMeasReportList") or []:
            granularity = (item.get("measReport") or {}).get("granulPeriod")
            if granularity is not None:
                break
    else:
        raise ValueError("unknown indication message format {}".format(kind))
    return reports, granularity
