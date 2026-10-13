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

import os
import tempfile
import threading

import asn1tools

E2SM_KPM_OID = "1.3.6.1.4.1.53148.1.2.2.2"
E2SM_RC_OID = "1.3.6.1.4.1.53148.1.1.2.3"
E2SM_CCC_OID = "1.3.6.1.4.1.53148.1.6.2.4"

ROLE_GNB = "gNB"
ROLE_DU = "gNB-DU"
ROLE_CU_UP = "gNB-CU-UP"
ROLE_OTHER = "other"

HANDOVER_CONTROL = (3, 1)

_ASN1_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asn1")
_compile_lock = threading.Lock()
_compiled = {}


def _kpm_spec():
    with _compile_lock:
        if "kpm" not in _compiled:
            _compiled["kpm"] = asn1tools.compile_files(
                [os.path.join(_ASN1_DIR, "e2sm-v5.00.asn"), os.path.join(_ASN1_DIR, "e2sm-kpm-v4.00.asn")], "per")
        return _compiled["kpm"]


def _rc_spec():
    with _compile_lock:
        if "rc" not in _compiled:
            with open(os.path.join(_ASN1_DIR, "e2sm-rc-v5.00.asn")) as f:
                text = f.read()
            text = text.replace("RANParameter-Name ::= PrintableString", "RANParameter-Name ::= IA5String")
            tmp = tempfile.NamedTemporaryFile("w", suffix=".asn", delete=False)
            try:
                tmp.write(text)
                tmp.close()
                _compiled["rc"] = asn1tools.compile_files(
                    [os.path.join(_ASN1_DIR, "e2sm-v5.00.asn"), tmp.name], "per")
            finally:
                os.unlink(tmp.name)
        return _compiled["rc"]


def node_role(node):
    kind = (node.get("gnbNodeType") or "").strip()
    if kind == "gNB_DU":
        return ROLE_DU
    if kind == "gNB_CU_UP":
        return ROLE_CU_UP
    if kind == "gNB":
        return ROLE_GNB
    name = node.get("ranName") or node.get("inventoryName") or ""
    if name.startswith("gnbd_"):
        return ROLE_DU
    if name.startswith("gnbc_"):
        return ROLE_CU_UP
    if name.startswith("gnb_"):
        return ROLE_GNB
    return ROLE_OTHER


def gnb_key(node):
    g = node.get("globalNbId") or {}
    if g.get("plmnId") and g.get("nbId"):
        return "{}/{}".format(g["plmnId"], g["nbId"])
    return node.get("ranName") or node.get("inventoryName")


def ran_functions(node):
    for key in ("gnb", "enb", "ng_eNB", "en_gNB"):
        funcs = (node.get(key) or {}).get("ranFunctions")
        if funcs:
            return funcs
    return []


def _definition_bytes(func):
    definition = func.get("ranFunctionDefinition") or ""
    try:
        return bytes.fromhex(definition)
    except (ValueError, TypeError):
        return definition.encode() if isinstance(definition, str) else b""


def _find_function(node, oid):
    for func in ran_functions(node):
        if func.get("ranFunctionOid") == oid:
            return func
    for func in ran_functions(node):
        if oid.encode() in _definition_bytes(func):
            return func
    return None


def decode_kpm(raw):
    desc = _kpm_spec().decode("E2SM-KPM-RANfunction-Description", raw)
    styles = {}
    for style in desc.get("ric-ReportStyle-List") or []:
        styles[int(style["ric-ReportStyle-Type"])] = [
            m["measName"] for m in style.get("measInfo-Action-List") or []]
    return styles


def decode_rc(raw):
    definition = _rc_spec().decode("E2SM-RC-RANFunctionDefinition", raw)
    control = set()
    ctrl = definition.get("ranFunctionDefinition-Control") or {}
    for style in ctrl.get("ric-ControlStyle-List") or []:
        style_id = int(style["ric-ControlStyle-Type"])
        for action in style.get("ric-ControlAction-List") or []:
            control.add((style_id, int(action["ric-ControlAction-ID"])))
    return control


def capabilities(node):
    caps = {
        "name": node.get("ranName") or node.get("inventoryName"),
        "role": node_role(node),
        "gnb": gnb_key(node),
        "kpm": None,
        "rc": None,
        "ccc": None,
        "errors": [],
    }

    func = _find_function(node, E2SM_KPM_OID)
    if func is not None:
        entry = {"ran_function_id": int(func["ranFunctionId"]), "report_styles": None}
        try:
            entry["report_styles"] = decode_kpm(_definition_bytes(func))
        except Exception as e:
            caps["errors"].append("E2SM-KPM definition not decodable: {}: {}".format(type(e).__name__, e))
        caps["kpm"] = entry

    func = _find_function(node, E2SM_RC_OID)
    if func is not None:
        entry = {"ran_function_id": int(func["ranFunctionId"]), "control": None}
        try:
            entry["control"] = sorted(decode_rc(_definition_bytes(func)))
        except Exception as e:
            caps["errors"].append("E2SM-RC definition not decodable: {}: {}".format(type(e).__name__, e))
        caps["rc"] = entry

    func = _find_function(node, E2SM_CCC_OID)
    if func is not None:
        caps["ccc"] = {"ran_function_id": int(func["ranFunctionId"])}

    return caps


def can_handover(caps):
    rc = caps.get("rc")
    if not rc:
        return False
    if rc.get("control") is None:
        return caps.get("role") == ROLE_GNB
    return list(HANDOVER_CONTROL) in [list(c) for c in rc["control"]]


def describe(caps):
    return "{} ({})".format(caps.get("name"), caps.get("role"))


def select_handover_node(caps_by_name, connected):
    candidates = [n for n in sorted(connected) if n in caps_by_name and can_handover(caps_by_name[n])]
    if len(candidates) == 1:
        return candidates[0]
    seen = ", ".join(describe(caps_by_name[n]) if n in caps_by_name else n for n in sorted(connected)) or "none"
    if not candidates:
        raise LookupError(
            "no CONNECTED E2 node offers E2SM-RC handover control (style 3, action 1). Connected: {}. "
            "Start the source gNB with enable_cu_cp_e2 and e2sm_rc_enabled".format(seen))
    raise LookupError(
        "{} CONNECTED E2 nodes offer E2SM-RC handover control: {} - several gNBs are connected, so the "
        "policy must set e2_node_id to the source gNB".format(len(candidates), ", ".join(candidates)))


def check_handover_node(caps_by_name, e2_node_id):
    caps = caps_by_name.get(e2_node_id)
    if caps is None or can_handover(caps):
        return
    same_gnb = [n for n, c in sorted(caps_by_name.items()) if c.get("gnb") == caps.get("gnb") and can_handover(c)]
    hint = " Use {} instead (the same gNB's node that offers it)".format(same_gnb[0]) if same_gnb else ""
    raise LookupError(
        "e2_node_id '{}' is a {} node and does not offer E2SM-RC handover control (style 3, action 1).{}".format(
            e2_node_id, caps.get("role"), hint))


def kpm_metrics_for(caps, wanted_by_role, style=1):
    wanted = list(wanted_by_role.get(caps.get("role"), []))
    return kpm_offered(caps, wanted, style)


def kpm_offered(caps, wanted, style):
    kpm = caps.get("kpm")
    if not kpm or not wanted:
        return [], []
    styles = kpm.get("report_styles")
    if styles is None:
        return list(wanted), []
    offered = set(styles.get(style, []))
    return [m for m in wanted if m in offered], [m for m in wanted if m not in offered]


def kpm_offers_style(caps, style):
    kpm = caps.get("kpm")
    if not kpm:
        return False
    styles = kpm.get("report_styles")
    return styles is not None and style in styles


def _aper_length(buf, pos):
    first = buf[pos]
    if first < 0x80:
        return first, pos + 1
    if first < 0xC0:
        return ((first & 0x3F) << 8) | buf[pos + 1], pos + 2
    raise ValueError("fragmented length")


def ric_request_id(pdu):
    buf = bytes(pdu)
    length, pos = _aper_length(buf, 3)
    end = min(len(buf), pos + length)
    pos += 1
    count = (buf[pos] << 8) | buf[pos + 1]
    pos += 2
    for _ in range(count):
        if pos + 3 > end:
            break
        ie_id = (buf[pos] << 8) | buf[pos + 1]
        ie_len, value = _aper_length(buf, pos + 3)
        if ie_id == 29 and ie_len >= 5:
            return (buf[value + 1] << 8) | buf[value + 2], (buf[value + 3] << 8) | buf[value + 4]
        pos = value + ie_len
    return None
