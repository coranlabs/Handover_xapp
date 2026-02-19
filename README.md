# Handover xApp

An xApp for the O-RAN SC near-real-time RIC that turns an A1 policy into an
inter-gNB **Xn handover** on the RAN, over the E2 interface.

A non-real-time RIC application decides *which user equipment should move where* and
expresses that as an A1 policy. This xApp receives the policy, encodes an
**E2SM-RC RIC Control Request** (RIC Control Style 3 "Connected Mode Mobility",
Control Action 1 "Handover Control"), sends it to the source gNB, and reports the
gNB's answer back on A1.

```
  rApp ──A1 policy (REST)──▶ A1 Mediator ──RMR 20010──▶ Handover xApp
                                                             │
                                          pre-flight: E2 Manager + E2SM-KPM
                                                             │
                                          RMR 12040 (RIC Control Request)
                                                             ▼
                                                      E2 Termination
                                                             │ E2AP / SCTP
                                                             ▼
                                                       source gNB
                                                             │ XnAP
                                                             ▼
                                                       target gNB
                                                             │
  rApp ◀──A1 response──── xApp ◀──RMR 12041 / 12042 (Control Acknowledge / Failure)
```

The A1 response is only sent once the gNB has answered, so a handover the RAN
rejects is reported as a failure rather than a success.

## The A1 policy

Policy type **20100** by default. The payload:

```json
{
  "amf_ue_ngap_id":    1,
  "target_nr_cell_id": "0x000001",
  "plmn":              "00101",
  "gnb_cu_ue_f1ap_id": 1,
  "e2_node_id":        "gnb_<plmn>_<gnb-id>"
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `amf_ue_ngap_id` | yes | Identifies the user equipment at the CU-CP. Integer, `0 .. 2^40-1` per TS 38.413 §9.3.3.1 |
| `target_nr_cell_id` | yes | 36-bit NR Cell Identity of the **target** cell. Hex string or integer |
| `plmn` | yes | Must match the RAN's PLMN |
| `gnb_cu_ue_f1ap_id` | no | Defaults to `amf_ue_ngap_id` |
| `e2_node_id` | no | Defaults to the connected E2 node, when there is exactly one |

Create the policy type and an instance through the A1 Mediator:

```bash
A1=http://<ric-host>:<a1-nodeport>/A1-P/v2

curl -X PUT "$A1/policytypes/20100" -H 'Content-Type: application/json' -d @policy-type.json
curl -X PUT "$A1/policytypes/20100/policies/ho-1" -H 'Content-Type: application/json' -d '{
  "amf_ue_ngap_id": 1,
  "target_nr_cell_id": "0x000001",
  "plmn": "00101"
}'
```

## HTTP endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /ric/v1/cells` | Latest measurements per E2 node, from E2SM-KPM indications |
| `GET /ric/v1/subscriptions` | Subscription state per node |
| `GET /ric/v1/xapp/health` | Liveness, subscription and indication counters |
