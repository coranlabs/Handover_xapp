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
import os
import signal
import sys
import time

from lib.xapp_core import XappCore

A1_POLICY_REQ = 20010

DEFAULT_POLICY_TYPE_ID = 20100


class HandoverXapp(XappCore):
    def __init__(self, config, http_server_port, rmr_port, policy_type_id):
        super(HandoverXapp, self).__init__(config, http_server_port, rmr_port)
        self.policy_type_id = policy_type_id
        self.rmr_hooks[A1_POLICY_REQ] = self.a1_policy_handler

    def a1_policy_handler(self, summary, payload, sbuf):
        print("[A1] policy received")

    @XappCore.launch_main
    def start(self):
        print("Handover xApp running: waiting for A1 policy (type {}) ...".format(self.policy_type_id))
        while self.is_active:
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
