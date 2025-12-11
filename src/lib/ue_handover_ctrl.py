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
import asn1tools

ASN1_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'asn1')

# --- PLMN helpers: "00101" -> the 3 octets E2/NGAP expect ---------------------

def mcc_ok(mcc_digits):
    return len(mcc_digits) == 3 and mcc_digits.isdigit()

def mnc_ok(mnc_digits):
    return (len(mnc_digits) == 2 or len(mnc_digits) == 3) and mnc_digits.isdigit()

def mcc_text_to_code(mcc_digits):
    """'001' -> internal MCC code, None if not 3 digits."""
    if not mcc_ok(mcc_digits):
        return None
    mcc_val = 0xf000
    mcc_val |= (int(mcc_digits[0]) << 8)
    mcc_val |= (int(mcc_digits[1]) << 4)
    mcc_val |= int(mcc_digits[2])
    return mcc_val

def mnc_text_to_code(mnc_digits):
    """'01' or '010' -> internal MNC code, None if not 2-3 digits."""
    if not mnc_ok(mnc_digits):
        return None
    mnc_val = 0xf000 if len(mnc_digits) == 3 else 0xff00
    if len(mnc_digits) == 3:
        mnc_val |= (int(mnc_digits[0]) << 8)
        mnc_val |= (int(mnc_digits[1]) << 4)
        mnc_val |= int(mnc_digits[2])
    else:
        mnc_val |= (int(mnc_digits[0]) << 4)
        mnc_val |= int(mnc_digits[1])
    return mnc_val

def codes_to_plmn_int(mcc_val, mnc_val):
    """Pack MCC and MNC codes into the 6-nibble PLMN int."""
    digit_slots = [0] * 6
    digit_slots[1] = (mcc_val & 0x0f00) >> 8  # MCC digit 1
    digit_slots[0] = (mcc_val & 0x00f0) >> 4  # MCC digit 2
    digit_slots[3] = mcc_val & 0x000f         # MCC digit 3

    if (mnc_val & 0xff00) == 0xff00:
        # 2-digit MNC
        digit_slots[2] = 0x0f               # MNC digit 1
        digit_slots[5] = (mnc_val & 0x00f0) >> 4  # MNC digit 2
        digit_slots[4] = mnc_val & 0x000f         # MNC digit 3
    else:
        # 3-digit MNC
        digit_slots[2] = (mnc_val & 0x0f00) >> 8  # MNC digit 1
        digit_slots[5] = (mnc_val & 0x00f0) >> 4  # MNC digit 2
        digit_slots[4] = mnc_val & 0x000f         # MNC digit 3

    plmn_val = 0
    for bit_pos, digit in zip((20, 16, 12, 8, 4, 0), digit_slots):
        plmn_val |= digit << bit_pos
    return plmn_val

def plmn_text_to_int(plmn_text):
    """'00101' -> packed PLMN int; 0 if the text is not a valid MCC+MNC."""
    if len(plmn_text) not in (5, 6):
        return 0

    mcc_val = mcc_text_to_code(plmn_text[:3])
    if mcc_val is None:
        return 0

    mnc_val = mnc_text_to_code(plmn_text[3:])
    if mnc_val is None:
        return 0

    return codes_to_plmn_int(mcc_val, mnc_val)

def mcc_from_plmn_int(plmn_val):
    """Recover the MCC code from a packed PLMN int."""
    mcc_val = 0xf000
    mcc_val |= (plmn_val & 0x0f0000) >> 8   # MCC digit 1
    mcc_val |= (plmn_val & 0xf00000) >> 16  # MCC digit 2
    mcc_val |= (plmn_val & 0x00f00) >> 8    # MCC digit 3
    return mcc_val

def mnc_from_plmn_int(plmn_val):
    """Recover the MNC code from a packed PLMN int."""
    short_mnc = ((plmn_val & 0x00f000) >> 12) == 0xf
    mnc_val = 0xf000
    mnc_val |= 0x0f00 if short_mnc else (plmn_val & 0x00f000) >> 4  # MNC digit 1
    mnc_val |= (plmn_val & 0xf) << 4                                 # MNC digit 2
    mnc_val |= (plmn_val & 0xf0) >> 4                                # MNC digit 3
    return mnc_val

def plmn_int_to_octets(plmn_val):
    """Packed PLMN int -> the 3 PLMN octets used on the wire."""
    mcc_val = mcc_from_plmn_int(plmn_val)
    mnc_val = mnc_from_plmn_int(plmn_val)
    return bytes([
        ((mcc_val & 0xf00) >> 8) + (mcc_val & 0xf0),
        (mcc_val & 0xf) + ((mnc_val & 0xf00) >> 4),
        ((mnc_val & 0xf) << 4) + ((mnc_val & 0xf0) >> 4)
    ])

def plmn_text_to_octets(plmn_text):
    """'00101' -> 3 PLMN octets (text -> int -> octets in one step)."""
    return plmn_int_to_octets(plmn_text_to_int(plmn_text))


# --- NR cell global identity --------------------------------------------------

class CellIdCodec(object):
    _schema_files = [ASN1_DIR+'/nr_cgi.asn']
    _asn_codec = asn1tools.compile_files(_schema_files, 'per')

    @staticmethod
    def _plmn_octets(plmn_in):
        """PLMN as text ("00101") or 3 raw bytes -> 3 bytes."""
        if isinstance(plmn_in, str):
            return plmn_text_to_octets(plmn_in)
        if isinstance(plmn_in, bytes):
            if len(plmn_in) != 3:
                raise ValueError("PLMN Identity must be 3 bytes when provided as bytes")
            return plmn_in
        raise ValueError("PLMN Identity must be string or bytes")

    @staticmethod
    def _cell_id_octets(cell_id):
        """36-bit cell id (int or 5 bytes) -> 5 bytes, left-aligned in 40 bits."""
        if isinstance(cell_id, int):
            if cell_id < 0 or cell_id > (1 << 36) - 1:
                raise ValueError("NR Cell Identity must fit in 36 bits")
            cell_val = cell_id
        elif isinstance(cell_id, bytes) and len(cell_id) == 5:
            cell_val = int.from_bytes(cell_id, byteorder='big')
        else:
            raise ValueError("NR Cell Identity must be int or 5 bytes")
        # only 36 of the 40 bits are used, so shift left by 4
        return (cell_val << 4).to_bytes(5, byteorder='big')

    @staticmethod
    def encode_cell_global_id(plmn_in, cell_id):
        """PLMN + NR cell id -> ASN.1 PER encoded NRCGI bytes."""
        cgi_struct = {
            'ext': False,
            'pLMN-Identity': CellIdCodec._plmn_octets(plmn_in),
            'nRCellIdentity': (CellIdCodec._cell_id_octets(cell_id), 36),
        }
        return CellIdCodec._asn_codec.encode('NRCGI', cgi_struct)


# --- E2SM-RC encoding ---------------------------------------------------------

class HandoverCodec(object):
    def __init__(self):
        super(HandoverCodec, self).__init__()
        schema_files = [ASN1_DIR+'/e2sm-v5.00.asn', ASN1_DIR+'/e2sm-rc-v5.00.asn']
        self.asn_codec = asn1tools.compile_files(schema_files,'per')

    def encode_ctrl_header(self, style_id, action_id, ue_tuple):
        """E2SM-RC control header (format 1) for one UE."""
        ctrl_hdr = {'ric-controlHeader-formats': ('controlHeader-Format1', {'ueID': ue_tuple, 'ric-Style-Type': style_id, 'ric-ControlAction-ID': action_id})}
        return self.asn_codec.encode('E2SM-RC-ControlHeader', ctrl_hdr)

    def encode_ctrl_body(self, msg_tree):
        """E2SM-RC control message from a ready-made dict."""
        return self.asn_codec.encode('E2SM-RC-ControlMessage', msg_tree)


# --- Handover command ---------------------------------------------------------

class HandoverController(object):
    """Cell-handover control: builds and sends the RIC Control Request that moves a UE."""

    def __init__(self, owner):
        super(HandoverController, self).__init__()
        self.owner = owner
        self.func_id = 3
        self.wire_codec = HandoverCodec()

        # helper variables
        self.requester_no = 0

    def bind_function_id(self, func_id):
        """Remember the RAN function ID the node advertises for E2SM-RC."""
        if not (isinstance(func_id, int) and 0 <= func_id <= 255):
            raise ValueError("RAN function id must fit the 1-byte field of the hand-built control request")
        self.func_id = func_id

    def next_request_id(self):
        """Rolling requestor id (1..254) so replies can be matched to commands."""
        self.requester_no += 1
        self.requester_no %= 255
        return self.requester_no

    def _wrap_ctrl_request(self, hdr_bytes, body_bytes, want_ack):
        requester_no = [0x00, self.next_request_id()]
        func_id = [0x00, self.func_id]
        hdr_len = len(hdr_bytes)
        body_len = len(body_bytes)
        # asn1tools has some issue to generate RIC-Control-Request from asn1 files, therefore we need to build it manually
        pdu_len = 33 + hdr_len + body_len
        if pdu_len > 255 or hdr_len > 254 or body_len > 254:
            raise ValueError("RIC Control Request too large for the hand-built 1-byte length fields")
        pdu = [0x00, 0x04, 0x00, pdu_len, 0x00, 0x00, 0x05, 0x00, 0x1d, 0x00, 0x05, 0x00, *requester_no, 0x00, 0x00, 0x00, 0x05,
               0x00, 0x02, *func_id,
               0x00, 0x16, 0x00, hdr_len+1, hdr_len, *hdr_bytes,
               0x00, 0x17, 0x00, body_len+1, body_len, *body_bytes,
               0x00, 0x15, 0x00, 0x01, want_ack << 6]
        return bytes(pdu)

    @staticmethod
    def _ue_identity(amf_ue_id, f1ap_ue_id, plmn_text):
        return ('gNB-UEID', {
            'amf-UE-NGAP-ID': amf_ue_id,
            'guami': {
                'pLMNIdentity': plmn_text_to_octets(plmn_text),
                'aMFRegionID': (b'\x00', 8),  # dummy value
                'aMFSetID':(b'\x00\x00', 10),  # dummy value
                'aMFPointer': (b'\x00', 6)  # dummy value
            },
            'gNB-CU-UE-F1AP-ID-List': [{'gNB-CU-UE-F1AP-ID': f1ap_ue_id}]
        })

    @staticmethod
    def _target_cell_body(target_cgi_bytes):
        # RAN parameters 1 > 2 > 3 are nested structures; parameter 4 holds the target NR CGI
        param_node = {"ranParameter-ID": 4,
                "ranParameter-valueType": ("ranP-Choice-ElementFalse",
                                           {"ranParameter-value": ("valueOctS", target_cgi_bytes)})}
        for param_no in (3, 2, 1):
            param_node = {"ranParameter-ID": param_no,
                    "ranParameter-valueType": ("ranP-Choice-Structure",
                                               {"ranParameter-Structure": {"sequence-of-ranParameters": [param_node]}})}
        return {"ric-controlMessage-formats": ("controlMessage-Format1", {"ranP-List": [param_node]})}

    def order_ue_handover(self, node_id, amf_ue_id, f1ap_ue_id, plmn_text, target_cell_id):
        """Tell `node_id` to hand the UE over to the target cell. True if RMR accepted the message."""
        if not node_id:
            raise ValueError("node_id is required for a handover order")
        if isinstance(plmn_text, str) and not plmn_text_to_int(plmn_text):
            raise ValueError("invalid PLMN {!r}: expected 5 or 6 digits (MCC+MNC)".format(plmn_text))
        for arg_name, arg_val in (("amf_ue_ngap_id", amf_ue_id), ("gnb_cu_ue_f1ap_id", f1ap_ue_id)):
            if not isinstance(arg_val, int) or arg_val < 0:
                raise ValueError("{} must be a non-negative integer".format(arg_name))
        # NR CGI encoding = (PLMN Identity + NR Cell Identity)
        target_cgi_bytes = CellIdCodec.encode_cell_global_id(plmn_text, target_cell_id)
        ue_ident = self._ue_identity(amf_ue_id, f1ap_ue_id, plmn_text)

        ctrl_hdr = self.wire_codec.encode_ctrl_header(style_id=3, action_id=1, ue_tuple=ue_ident)
        ctrl_body = self.wire_codec.encode_ctrl_body(self._target_cell_body(target_cgi_bytes))
        wire_bytes = self._wrap_ctrl_request(ctrl_hdr, ctrl_body, 1)
        return self.owner.push_rmr(node_id, wire_bytes, 12040)
