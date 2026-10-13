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
from enum import Enum
import asn1tools

ASN1_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'asn1')

class ServiceModel(Enum):
    UNKNOWN = 0
    CELL_REPORTS = 1
    UE_CONTROL = 2

class CellLoadMonitor(object):
    """Cell-load monitoring: asks an E2 node for periodic KPM reports and decodes them."""

    def __init__(self, owner):
        super(CellLoadMonitor, self).__init__()
        self.owner = owner
        self.func_id = 2
        self.wire_codec = CellLoadCodec()

    def bind_function_id(self, func_id):
        """Remember the RAN function ID the node advertises for E2SM-KPM."""
        self.func_id = func_id

    def start_cell_report(self, node_id, period_ms, metrics, granularity_ms, report_callback):
        """Subscribe to a periodic cell-level report (KPM report style 1)."""
        if not node_id:
            raise ValueError("node_id is required for a KPM report")
        if not (isinstance(period_ms, int) and period_ms > 0):
            raise ValueError("period_ms must be a positive integer (ms)")
        trigger_bytes = self.wire_codec.encode_trigger(period_ms)
        action_bytes = self.wire_codec.encode_report_action(metrics, granularity_ms)
        return self.owner.open_e2_feed(node_id, self.func_id, trigger_bytes, action_bytes, report_callback, ServiceModel.CELL_REPORTS)

    def _start_ue_level_report(self, node_id, period_ms, action_bytes, report_callback):
        if not node_id:
            raise ValueError("node_id is required for a KPM report")
        if not (isinstance(period_ms, int) and period_ms > 0):
            raise ValueError("period_ms must be a positive integer (ms)")
        trigger_bytes = self.wire_codec.encode_trigger(period_ms)
        return self.owner.open_e2_feed(node_id, self.func_id, trigger_bytes, action_bytes, report_callback, ServiceModel.CELL_REPORTS)

    def start_ue_report(self, node_id, period_ms, ue_id, metrics, granularity_ms, report_callback):
        action_bytes = self.wire_codec.encode_ue_action(ue_id, metrics, granularity_ms)
        return self._start_ue_level_report(node_id, period_ms, action_bytes, report_callback)

    def start_condition_report(self, node_id, period_ms, conditions, metrics, granularity_ms, report_callback):
        action_bytes = self.wire_codec.encode_condition_action(conditions, metrics, granularity_ms)
        return self._start_ue_level_report(node_id, period_ms, action_bytes, report_callback)

    def start_matched_ue_report(self, node_id, period_ms, ue_conditions, metrics, granularity_ms, report_callback):
        action_bytes = self.wire_codec.encode_matched_ue_action(ue_conditions, metrics, granularity_ms)
        return self._start_ue_level_report(node_id, period_ms, action_bytes, report_callback)

    def start_ue_list_report(self, node_id, period_ms, ue_ids, metrics, granularity_ms, report_callback):
        action_bytes = self.wire_codec.encode_ue_list_action(ue_ids, metrics, granularity_ms)
        return self._start_ue_level_report(node_id, period_ms, action_bytes, report_callback)

    def decode_indication(self, indication):
        """Return (header, message) dicts decoded from a RIC indication."""
        hdr = self.wire_codec.decode_header(indication.indication_header)
        report = self.wire_codec.decode_report(indication.indication_message)
        return hdr, report


class CellLoadCodec(object):
    def __init__(self):
        super(CellLoadCodec, self).__init__()
        schema_files = [ASN1_DIR+'/e2sm-v5.00.asn', ASN1_DIR+'/e2sm-kpm-v4.00.asn']
        self.asn_codec = asn1tools.compile_files(schema_files,'per')

    def encode_trigger(self, period_ms):
        """Event trigger: report every `period_ms` ms."""
        trigger_def = {'eventDefinition-formats': ('eventDefinition-Format1', {'reportingPeriod': period_ms})}
        return self.asn_codec.encode('E2SM-KPM-EventTriggerDefinition', trigger_def)

    def encode_report_action(self, metrics, granularity_ms=100):
        """Action definition (format 1): which metrics to report and how finely."""
        if not isinstance(metrics, list):
            metrics = [metrics]
        if not metrics:
            raise ValueError("at least one metric name is required")

        # TODO: pack also labels
        meas_list = [{'measType': ('measName', metric), 'labelInfoList': [{'measLabel': {'noLabel': 'true'}}]}
                      for metric in metrics]
        action_def = {'ric-Style-Type': 1,
                  'actionDefinition-formats': ('actionDefinition-Format1', {
                      'measInfoList': meas_list,
                      'granulPeriod': granularity_ms
                      })
                 }
        return self.asn_codec.encode('E2SM-KPM-ActionDefinition', action_def)

    @staticmethod
    def _meas_info(metrics):
        if not isinstance(metrics, list):
            metrics = [metrics]
        if not metrics:
            raise ValueError("at least one metric name is required")
        return [{'measType': ('measName', metric), 'labelInfoList': [{'measLabel': {'noLabel': 'true'}}]}
                for metric in metrics]

    @staticmethod
    def _du_ue_id(f1ap_ue_id):
        return ('gNB-DU-UEID', {'gNB-CU-UE-F1AP-ID': f1ap_ue_id})

    def encode_ue_action(self, ue_id, metrics, granularity_ms=100):
        action_def = {'ric-Style-Type': 2,
                      'actionDefinition-formats': ('actionDefinition-Format2', {
                          'ueID': self._du_ue_id(ue_id),
                          'subscriptInfo': {'measInfoList': self._meas_info(metrics), 'granulPeriod': granularity_ms}
                          })
                     }
        return self.asn_codec.encode('E2SM-KPM-ActionDefinition', action_def)

    def encode_condition_action(self, conditions, metrics, granularity_ms=100):
        if not isinstance(metrics, list):
            metrics = [metrics]
        if not metrics:
            raise ValueError("at least one metric name is required")
        action_def = {'ric-Style-Type': 3,
                      'actionDefinition-formats': ('actionDefinition-Format3', {
                          'measCondList': [{'measType': ('measName', metric), 'matchingCond': conditions}
                                           for metric in metrics],
                          'granulPeriod': granularity_ms
                          })
                     }
        return self.asn_codec.encode('E2SM-KPM-ActionDefinition', action_def)

    def encode_matched_ue_action(self, ue_conditions, metrics, granularity_ms=100):
        action_def = {'ric-Style-Type': 4,
                      'actionDefinition-formats': ('actionDefinition-Format4', {
                          'matchingUeCondList': ue_conditions,
                          'subscriptionInfo': {'measInfoList': self._meas_info(metrics), 'granulPeriod': granularity_ms}
                          })
                     }
        return self.asn_codec.encode('E2SM-KPM-ActionDefinition', action_def)

    def encode_ue_list_action(self, ue_ids, metrics, granularity_ms=100):
        action_def = {'ric-Style-Type': 5,
                      'actionDefinition-formats': ('actionDefinition-Format5', {
                          'matchingUEidList': [{'ueID': self._du_ue_id(ue_id)} for ue_id in ue_ids],
                          'subscriptionInfo': {'measInfoList': self._meas_info(metrics), 'granulPeriod': granularity_ms}
                          })
                     }
        return self.asn_codec.encode('E2SM-KPM-ActionDefinition', action_def)

    def decode_header(self, raw):
        """Decode a KPM indication header (format 1)."""
        return self.asn_codec.decode('E2SM-KPM-IndicationHeader-Format1', raw)

    def decode_report(self, raw):
        """Decode a KPM indication message (the measurement report)."""
        return self.asn_codec.decode('E2SM-KPM-IndicationMessage', raw)
