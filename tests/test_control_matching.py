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
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/opt/xapp" if os.path.isdir("/opt/xapp/lib") else os.path.join(HERE, "..", "src"))

import ho_xapp
from lib import e2_nodes
from lib.ue_handover_ctrl import HandoverController


class FakeParent(object):
    pass


def control_request(requestor):
    m = HandoverController(FakeParent())
    m.requester_no = requestor - 1
    return bytes(m._wrap_ctrl_request([1, 2, 3], [4, 5, 6, 7], 1))


def control_outcome(requestor, instance=0, success=True):
    ies = bytes([0x00, 0x1d, 0x00, 0x05, 0x00, requestor >> 8, requestor & 0xFF, instance >> 8, instance & 0xFF,
                 0x00, 0x05, 0x00, 0x02, 0x00, 0x03])
    value = bytes([0x00, 0x00, 0x02]) + ies
    return bytes([0x20 if success else 0x40, 0x04, 0x00, len(value)]) + value


def bare():
    x = ho_xapp.HandoverXapp.__new__(ho_xapp.HandoverXapp)
    x.pending_lock = threading.Lock()
    x.pending_controls = {}
    return x


class RequestId(unittest.TestCase):
    def test_parses_our_own_request(self):
        self.assertEqual(e2_nodes.ric_request_id(control_request(7)), (7, 0))

    def test_parses_outcome(self):
        self.assertEqual(e2_nodes.ric_request_id(control_outcome(300, 5)), (300, 5))

    def test_garbage_raises_or_none(self):
        try:
            self.assertIsNone(e2_nodes.ric_request_id(bytes([0x20, 0x04, 0x00, 0x03, 0x00, 0x00, 0x00])))
        except (IndexError, ValueError):
            pass


class Matching(unittest.TestCase):
    def outcome(self, x, meid, payload, mtype=ho_xapp.RIC_CONTROL_ACK):
        x.control_outcome_handler({"message type": mtype, "meid": meid.encode()}, payload, None)

    def test_matching_requestor_completes(self):
        x = bare()
        ev = threading.Event()
        x.pending_controls["A"] = {"event": ev, "outcome": None, "requestor_id": 9}
        self.outcome(x, "A", control_outcome(9))
        self.assertTrue(ev.is_set())
        self.assertEqual(x.pending_controls["A"]["outcome"], "ACK")

    def test_late_answer_for_previous_request_ignored(self):
        x = bare()
        ev = threading.Event()
        x.pending_controls["A"] = {"event": ev, "outcome": None, "requestor_id": 10}
        self.outcome(x, "A", control_outcome(9), ho_xapp.RIC_CONTROL_FAILURE)
        self.assertFalse(ev.is_set())
        self.assertIsNone(x.pending_controls["A"]["outcome"])

    def test_answer_for_other_node_not_credited(self):
        x = bare()
        ev = threading.Event()
        x.pending_controls["A"] = {"event": ev, "outcome": None, "requestor_id": 9}
        self.outcome(x, "B", control_outcome(9))
        self.assertFalse(ev.is_set())

    def test_unparseable_payload_falls_back_to_node(self):
        x = bare()
        ev = threading.Event()
        x.pending_controls["A"] = {"event": ev, "outcome": None, "requestor_id": 9}
        self.outcome(x, "A", b"\x01")
        self.assertTrue(ev.is_set())


if __name__ == "__main__":
    unittest.main()
