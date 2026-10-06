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

import copy
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
if os.path.isdir("/opt/xapp/lib"):
    sys.path.insert(0, "/opt/xapp")

from lib import e2_nodes

CUCP = "gnb_001_001_000001"
DU = "gnbd_001_001_000001_0"
CUUP = "gnbc_001_001_000001_0"

ROLES = {
    e2_nodes.ROLE_GNB: ["RRC.ConnMean", "RRC.ConnMax", "RRC.ConnEstabAtt"],
    e2_nodes.ROLE_DU: ["RRU.PrbUsedDl", "RRU.PrbUsedUl", "RRU.PrbAvailDl", "DRB.UEThpDl", "DRB.UEThpUl"],
    e2_nodes.ROLE_CU_UP: ["DRB.PacketSuccessRateUlgNBUu", "DRB.PdcpReordDelayUl"],
}


def load(name):
    with open(os.path.join(HERE, "fixtures", "nodeb_{}.json".format(name))) as f:
        return json.load(f)


def second_gnb(node, gnb_hex, nb_id_bits):
    other = copy.deepcopy(node)
    other["ranName"] = node["ranName"].replace("000001", gnb_hex)
    other["globalNbId"]["nbId"] = nb_id_bits
    return other


class Roles(unittest.TestCase):
    def test_roles_from_gnb_node_type(self):
        self.assertEqual(e2_nodes.node_role(load(CUCP)), e2_nodes.ROLE_GNB)
        self.assertEqual(e2_nodes.node_role(load(DU)), e2_nodes.ROLE_DU)
        self.assertEqual(e2_nodes.node_role(load(CUUP)), e2_nodes.ROLE_CU_UP)

    def test_roles_from_name_when_type_missing(self):
        for name, role in ((CUCP, e2_nodes.ROLE_GNB), (DU, e2_nodes.ROLE_DU), (CUUP, e2_nodes.ROLE_CU_UP)):
            node = load(name)
            node.pop("gnbNodeType")
            self.assertEqual(e2_nodes.node_role(node), role)

    def test_all_units_belong_to_one_gnb(self):
        keys = {e2_nodes.gnb_key(load(n)) for n in (CUCP, DU, CUUP)}
        self.assertEqual(keys, {"00F110/0000000000000000000001"})


class Capabilities(unittest.TestCase):
    def test_cucp(self):
        caps = e2_nodes.capabilities(load(CUCP))
        self.assertEqual(caps["errors"], [])
        self.assertEqual(caps["kpm"]["ran_function_id"], 2)
        self.assertEqual(sorted(caps["kpm"]["report_styles"]), [1])
        self.assertIn("RRC.ConnMean", caps["kpm"]["report_styles"][1])
        self.assertEqual(len(caps["kpm"]["report_styles"][1]), 9)
        self.assertEqual(caps["rc"], {"ran_function_id": 3, "control": [(3, 1)]})
        self.assertIsNone(caps["ccc"])
        self.assertTrue(e2_nodes.can_handover(caps))

    def test_du(self):
        caps = e2_nodes.capabilities(load(DU))
        self.assertEqual(caps["errors"], [])
        self.assertEqual(sorted(caps["kpm"]["report_styles"]), [1, 2, 3, 4, 5])
        self.assertEqual(len(caps["kpm"]["report_styles"][1]), 15)
        self.assertEqual(caps["rc"]["control"], [(2, 6)])
        self.assertFalse(e2_nodes.can_handover(caps))

    def test_cuup(self):
        caps = e2_nodes.capabilities(load(CUUP))
        self.assertEqual(caps["errors"], [])
        self.assertEqual(caps["kpm"]["report_styles"][1], ["DRB.PacketSuccessRateUlgNBUu", "DRB.PdcpReordDelayUl"])
        self.assertEqual(caps["rc"]["control"], [])
        self.assertFalse(e2_nodes.can_handover(caps))

    def test_single_node_fixture(self):
        caps = e2_nodes.capabilities(load("cucp_only"))
        self.assertTrue(e2_nodes.can_handover(caps))

    def test_undecodable_rc_falls_back_to_role(self):
        for name, expected in ((CUCP, True), (DU, False)):
            node = load(name)
            for f in node["gnb"]["ranFunctions"]:
                if f["ranFunctionOid"] == e2_nodes.E2SM_RC_OID:
                    f["ranFunctionDefinition"] = "FFFF"
            caps = e2_nodes.capabilities(node)
            self.assertIsNone(caps["rc"]["control"])
            self.assertTrue(caps["errors"])
            self.assertEqual(e2_nodes.can_handover(caps), expected)

    def test_function_found_by_definition_when_oid_field_missing(self):
        node = load(CUCP)
        for f in node["gnb"]["ranFunctions"]:
            f.pop("ranFunctionOid")
        caps = e2_nodes.capabilities(node)
        self.assertEqual(caps["kpm"]["ran_function_id"], 2)
        self.assertEqual(caps["rc"]["ran_function_id"], 3)


class Selection(unittest.TestCase):
    def setUp(self):
        self.caps = {n: e2_nodes.capabilities(load(n)) for n in (CUCP, DU, CUUP)}

    def test_cucp_only(self):
        self.assertEqual(e2_nodes.select_handover_node({CUCP: self.caps[CUCP]}, {CUCP}), CUCP)

    def test_three_units_pick_cucp(self):
        self.assertEqual(e2_nodes.select_handover_node(self.caps, {CUCP, DU, CUUP}), CUCP)

    def test_no_handover_capable_node(self):
        with self.assertRaises(LookupError) as ctx:
            e2_nodes.select_handover_node(self.caps, {DU, CUUP})
        self.assertIn("no CONNECTED E2 node offers", str(ctx.exception))

    def test_two_gnbs_need_explicit_node(self):
        other = second_gnb(load(CUCP), "000002", "0000000000000000000010")
        caps = dict(self.caps)
        caps[other["ranName"]] = e2_nodes.capabilities(other)
        with self.assertRaises(LookupError) as ctx:
            e2_nodes.select_handover_node(caps, set(caps))
        self.assertIn("must set e2_node_id", str(ctx.exception))

    def test_explicit_du_rejected_with_hint(self):
        with self.assertRaises(LookupError) as ctx:
            e2_nodes.check_handover_node(self.caps, DU)
        self.assertIn("Use {} instead".format(CUCP), str(ctx.exception))

    def test_explicit_cucp_accepted(self):
        e2_nodes.check_handover_node(self.caps, CUCP)

    def test_explicit_unknown_node_left_to_preflight(self):
        e2_nodes.check_handover_node(self.caps, "gnb_999_999_000001")


class Metrics(unittest.TestCase):
    def test_each_role_gets_its_own_offered_metrics(self):
        for name in (CUCP, DU, CUUP):
            caps = e2_nodes.capabilities(load(name))
            wanted, missing = e2_nodes.kpm_metrics_for(caps, ROLES)
            self.assertEqual(wanted, ROLES[caps["role"]])
            self.assertEqual(missing, [])

    def test_unoffered_metric_is_dropped(self):
        caps = e2_nodes.capabilities(load(DU))
        wanted, missing = e2_nodes.kpm_metrics_for(caps, {e2_nodes.ROLE_DU: ["RRU.PrbUsedDl", "RRC.ConnMean"]})
        self.assertEqual(wanted, ["RRU.PrbUsedDl"])
        self.assertEqual(missing, ["RRC.ConnMean"])

    def test_cucp_metrics_not_sent_to_du(self):
        caps = e2_nodes.capabilities(load(DU))
        wanted, missing = e2_nodes.kpm_metrics_for(caps, {e2_nodes.ROLE_GNB: ROLES[e2_nodes.ROLE_GNB]})
        self.assertEqual(wanted, [])

    def test_undecodable_kpm_uses_configured_list(self):
        node = load(DU)
        for f in node["gnb"]["ranFunctions"]:
            if f["ranFunctionOid"] == e2_nodes.E2SM_KPM_OID:
                f["ranFunctionDefinition"] = "00"
        caps = e2_nodes.capabilities(node)
        self.assertIsNone(caps["kpm"]["report_styles"])
        wanted, missing = e2_nodes.kpm_metrics_for(caps, ROLES)
        self.assertEqual(wanted, ROLES[e2_nodes.ROLE_DU])


if __name__ == "__main__":
    unittest.main()
