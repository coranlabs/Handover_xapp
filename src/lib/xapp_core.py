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
import time
import json
import socket
import logging
import threading

import ricxappframe
from ricxappframe.xapp_frame import rmr
import ricxappframe.xapp_subscribe as subscribe
import ricxappframe.xapp_rest as ricrest
from ricxappframe.e2ap.asn1 import IndicationMsg
from .cell_load_reports import ServiceModel, CellLoadMonitor
from .ue_handover_ctrl import HandoverController


class FeedRecord(object):
    def __init__(self):
        super(FeedRecord, self).__init__()
        self.service_model = ServiceModel.UNKNOWN
        self.feed_id = None
        self.indication_key = None  # Subscription ID used in RIC indication msgs
        self.on_report = None

class XappCore(object):
    def __init__(self, settings=None, rest_port_in=8090, rmr_listen_in=4560, rmr_opts=0x00):
        super(XappCore, self).__init__()
        self.host_ip = os.getenv("RMR_SRC_ID") or socket.gethostbyname(socket.gethostname())
        self.rest_bind_addr = "0.0.0.0"
        self.rest_port = rest_port_in
        self.rmr_listen_port = rmr_listen_in
        self.submgr_url = os.getenv("SUBMGR_URI", "http://service-ricplt-submgr-http.ricplt:8088/ric/v1")
        self.submgr_timeout_s = float(os.getenv("SUBMGR_TIMEOUT_S", "10"))
        self.worker_thread = None

        if settings is not None:
            # TODO: read config
            pass

        self.load_monitor = CellLoadMonitor(self)
        self.handover_ctrl = HandoverController(self)
        # dict to store active subscriptions
        self.active_feeds = {}
        self.early_feed_outcomes = {}
        self.feeds_lock = threading.Lock()
        # msg_type -> callback(msg_info, wire_bytes, msg_buf) for message types the base
        # loop does not handle itself (e.g. A1_POLICY_REQ = 20010)
        self.rmr_hooks = {}

        # helper variables
        self.is_active = False
        
        # Initialize RMR client.
        bind_addr = str(self.rmr_listen_port).encode('utf-8')
        self.rmr_ctx = rmr.rmr_init(bind_addr, rmr.RMR_MAX_RCV_BYTES, rmr_opts) # flag: do not start an additional route collector thread
        while rmr.rmr_ready(self.rmr_ctx) == 0:
            time.sleep(1)

        rmr.rmr_set_stimeout(self.rmr_ctx, 1)
        self.rmr_scratch_buf = rmr.rmr_alloc_msg(self.rmr_ctx, 2000)
        time.sleep(0.1)

        # Initialize Subscriber to talk to Subscription Manager over REST API
        self.submgr_client = subscribe.NewSubscriber(self.submgr_url)

        # Initialize subEndPoint with my IP and ports
        self.callback_host = os.getenv("SUBSCRIPTION_CLIENT_HOST") or self.host_ip.replace("-rmr.", "-http.")
        self.callback_endpoint = self.submgr_client.SubscriptionParamsClientEndpoint(self.callback_host, self.rest_port, self.rmr_listen_port)

        # Create a HTTP server and set the URI handler callbacks
        self.rest_server = ricrest.ThreadedHTTPServer(self.rest_bind_addr, self.rest_port)
        if self.submgr_client.ResponseHandler(self._on_submgr_reply, self.rest_server) is not True:
            print("Error when trying to set the subscription reponse callback")
        self.rest_server.start()

    @classmethod
    def launch_main(cls, target_fn):
        def run_wrapper(self, *fn_args, **fn_kwargs):
            self.is_active = True
            self.worker_thread = threading.Thread(target=target_fn, args=(self, *fn_args), kwargs=fn_kwargs)
            self.worker_thread.start()
            self._pump_messages()
        return run_wrapper

    def _make_rest_reply(self,http_code=200, reply_text="OK"):
        return {'response': reply_text, 'status': http_code, 'payload': None, 'ctype': 'application/json', 'attachment': None, 'mode': 'plain'}

    def _on_submgr_reply(self, handler_name, url_path, body, content_type):
        body = json.loads(body)
        sub_id = body['SubscriptionId']
        instance = (body.get('SubscriptionInstances') or [{}])[0]
        indication_key = instance.get("E2EventInstanceId", 0)
        print("Received Subscription ID to E2EventInstanceId mapping: {} -> {}".format(sub_id, indication_key))
        failed = not indication_key
        with self.feeds_lock:
            if sub_id not in self.active_feeds:
                self.early_feed_outcomes[sub_id] = indication_key
                while len(self.early_feed_outcomes) > 256:
                    self.early_feed_outcomes.pop(next(iter(self.early_feed_outcomes)))
            elif failed:
                self.active_feeds.pop(sub_id, None)
            else:
                self.active_feeds[sub_id].indication_key = indication_key
                # update the key, as it is more convenient to use E2EventInstanceId that is used in RIC indication msgs
                self.active_feeds[indication_key]= self.active_feeds.pop(sub_id)
        self.on_feed_outcome(sub_id, indication_key, failed, instance)

        reply = self._make_rest_reply()
        reply['payload'] = ("{}")
        return reply

    def on_feed_outcome(self, feed_id, indication_key, failed, instance):
        pass

    def open_e2_feed(self, node_id, func_id, trigger_bytes, action_bytes, report_callback, service_model=ServiceModel.UNKNOWN):
        """Send a RIC Subscription Request via the Subscription Manager and remember its callback."""
        if not node_id:
            raise ValueError("node_id is required to open an E2 feed")
        if report_callback is not None and not callable(report_callback):
            raise TypeError("report_callback must be callable")
        action_no = 1 # Now only 1 action in a Subscription Request
        # Need to transform byte data for the REST request
        action_bytes = list(action_bytes)
        action_item = self.submgr_client.ActionToBeSetup(action_no, "report", action_bytes)

        # Need to transform byte data for the REST request
        trigger_bytes = list(trigger_bytes)

        xapp_instance_no = 1234 # TODO: what is this?
        sub_detail = self.submgr_client.SubscriptionDetail(xapp_instance_no, trigger_bytes, [action_item])

        # Create and send RIC Subscription Request
        sub_request = self.submgr_client.SubscriptionParams(None, self.callback_endpoint, node_id, func_id, None, [sub_detail])
        reply = self.submgr_client.api.request(method="POST", url=self.submgr_url + "/subscriptions", headers=None,
                                               body=sub_request.to_dict(), _request_timeout=self.submgr_timeout_s)
        body, fail_reason, http_code = reply.data, reply.reason, reply.status
        if http_code not in (200, 201):
            raise RuntimeError("Subscription Manager answered HTTP {} {}: {}".format(http_code, fail_reason, body))

        # Decode RIC Subscription Response
        try:
            feed_id = json.loads(body)['SubscriptionId']
        except (ValueError, KeyError, TypeError):
            raise RuntimeError("Subscription to {} failed: status={} reason={} body={}".format(node_id, http_code, fail_reason, body))
        print("Successfully subscribed with Subscription ID: ", feed_id)

        feed = FeedRecord()
        feed.service_model = service_model
        feed.feed_id = feed_id
        feed.on_report = report_callback
        # Store active subscription in the dict
        with self.feeds_lock:
            early = self.early_feed_outcomes.pop(feed_id, None)
            if early is None:
                self.active_feeds[feed_id] = feed
            elif early:
                feed.indication_key = early
                self.active_feeds[early] = feed
        return feed_id

    def close_e2_feed(self, feed_id):
        """Cancel one subscription. Returns the HTTP status of the Subscription Manager."""
        print("Unsubscribe Subscription ID: ", feed_id)
        try:
            reply = self.submgr_client.api.request(method="DELETE", url=self.submgr_url + "/subscriptions/" + feed_id,
                                                   headers=None, _request_timeout=self.submgr_timeout_s)
            http_code = reply.status
        except Exception as err:
            http_code = getattr(err, "status", None)
            if http_code is None:
                raise
        if http_code in (200, 204, 404):
            print("Unsubscribed (HTTP {}) Subscription ID: ".format(http_code), feed_id)
        else:
            print("Error during unsubscribing from Subscription ID: ", feed_id, http_code)
        return http_code

    def forget_feed(self, feed_id):
        with self.feeds_lock:
            for key, feed in list(self.active_feeds.items()):
                if feed.feed_id == feed_id:
                    self.active_feeds.pop(key, None)
            self.early_feed_outcomes.pop(feed_id, None)

    def close_all_feeds(self):
        """Cancel every active subscription (used on shutdown)."""
        with self.feeds_lock:
            feed_ids = sorted({feed.feed_id for feed in self.active_feeds.values() if feed.feed_id})
        for feed_id in feed_ids:
            try:
                self.close_e2_feed(feed_id)
            except Exception as err:
                print("Error during unsubscribing from Subscription ID: ", feed_id, err)

    def push_rmr(self, node_id, wire_bytes, msg_type, max_tries=5):
        """Send `wire_bytes` as RMR message `msg_type` to the node `node_id`. Returns True if RMR accepted it."""
        if not wire_bytes:
            raise ValueError("RMR payload must not be empty")
        if max_tries < 1:
            raise ValueError("max_tries must be at least 1")
        msg_buf = rmr.rmr_alloc_msg(self.rmr_ctx, len(wire_bytes), mtype=msg_type)
        rmr.set_payload_and_length(wire_bytes, msg_buf)
        rmr.generate_and_set_transaction_id(msg_buf)
        msg_buf.contents.state = 0
        msg_buf.contents.mtype = msg_type
        msg_buf.contents.sub_id = -1
        rmr.rmr_set_meid(msg_buf, node_id.encode("utf8"))

        for try_no in range(max_tries):
            msg_buf = rmr.rmr_send_msg(self.rmr_ctx, msg_buf)
            send_state = msg_buf.contents.state
            if send_state == 0:
                print("[RMR] sent mtype={} meid={} len={}".format(msg_type, node_id, len(wire_bytes)))
                rmr.rmr_free_msg(msg_buf)
                return True
            if send_state == 10:
                time.sleep(0.1)
                continue
            break

        print("[RMR] SEND FAILED mtype={} meid={} state={} ({})".format(
            msg_type, node_id, send_state,
            {2: "NO ENDPOINT/ROUTE for this mtype+meid", 10: "retry/backpressure"}.get(send_state, "see RMR_ERR_*")))
        rmr.rmr_free_msg(msg_buf)
        return False

    def _dispatch_indication(self, msg_info, msg_buf):
        """Decode one RIC INDICATION and hand it to the callback registered for its subscription."""
        node_name = str(msg_info['meid'].decode('utf-8'))
        body = rmr.get_payload(msg_buf)
        try:
            indication_key = msg_info['subscription id']
            indication = IndicationMsg()
            indication.decode(body)
            feed = self.active_feeds.get(indication_key, None)
            if feed is None or feed.on_report is None:
                return

            report_cb = feed.on_report
            feed_id = indication_key
            if feed.service_model == ServiceModel.CELL_REPORTS:
                # if RIC Indication from CELL_REPORTS then decode
                report_hdr, report_body = self.load_monitor.decode_indication(indication)
                report_cb(node_name, feed_id, report_hdr, report_body)
            else:
                # in other cases just pass undecoded byte data
                report_cb(node_name, feed_id, indication.indication_header, indication.indication_message)
        except Exception as err:
            print("Error during RIC indication decoding: {}".format(err))

    def _pump_messages(self):
        """Main receive loop: indications, control ack/failure logging, then custom handlers."""
        while self.is_active:
            try:
                msg_buf = rmr.rmr_torcv_msg(self.rmr_ctx, None, 100)
                msg_info = rmr.message_summary(msg_buf)
            except Exception as err:
                continue

            if msg_info[rmr.RMR_MS_MSG_STATE] == 0: # RMR_OK
                # Check if RIC INDICATION message
                if (msg_info['message type'] == 12050):
                    self._dispatch_indication(msg_info, msg_buf)
                if (msg_info['message type'] == 12041):
                    print("Received RIC_CONTROL_ACK")
                if (msg_info['message type'] == 12042):
                    print("Received RIC_CONTROL_FAILURE")
                hook = self.rmr_hooks.get(msg_info['message type'])
                if hook is not None:
                    try:
                        hook(msg_info, rmr.get_payload(msg_buf), msg_buf)
                    except Exception as err:
                        print("Error in custom handler for mtype {}: {}".format(msg_info['message type'], err))

            rmr.rmr_free_msg(msg_buf)

    def shutdown(self):
        """Unsubscribe, stop HTTP and RMR, join the worker thread and exit."""
        self.close_all_feeds()
        self.rest_server.stop()
        rmr.rmr_close(self.rmr_ctx)
        self.is_active = False
        if (self.worker_thread is not None):
            self.worker_thread.join(timeout=15)
        sys.exit(0)

    def on_signal(self, signum, stack_frame):
        """SIGINT/SIGTERM hook: shut down cleanly."""
        self.shutdown()
