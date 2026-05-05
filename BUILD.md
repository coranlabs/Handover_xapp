# Build and deploy

How to build the handover xApp and run it as a Pod on an O-RAN SC near-real-time
RIC. Verified against the `l-release` platform (charts 3.0.0) on Kubernetes 1.28
with the containerd runtime.

## What you need

- A running near-real-time RIC with the `ricplt` and `ricxapp` namespaces
- `kubectl` against that cluster, and shell access to a node to load the image
- Docker or any OCI builder
- A gNB whose E2 agent connects to the RIC and advertises **E2SM-RC**

## 1. Build the image

```bash
git clone <this-repository> handover-xapp
cd handover-xapp
docker build -t handover-xapp:1.0.0 .
```

The build fetches RMR and `riclibe2ap` from the O-RAN SC package repository and
installs the O-RAN SC Python xApp framework at a pinned commit, so repeated builds
of the same source produce the same dependencies. To move the framework forward,
override the pin:

```bash
docker build --build-arg XAPP_FRAME_COMMIT=<sha> -t handover-xapp:1.0.0 .
```

## 2. Make the image visible to Kubernetes

**Kubernetes does not see images in the Docker daemon when the cluster runs
containerd.** Building on a node is not enough; the image has to be in
containerd's `k8s.io` namespace, or in a registry the cluster can pull from.

For a single-node RIC, export from Docker and import into containerd:

```bash
docker save handover-xapp:1.0.0 -o handover-xapp.tar
sudo ctr -n k8s.io images import handover-xapp.tar
sudo ctr -n k8s.io images ls | grep handover-xapp
```

For a multi-node cluster, push to a registry instead and change `image:` in
`deploy/handover-xapp.yaml` to the registry path, leaving `imagePullPolicy` to
default.

If you skip this step the Pod stays in `ErrImageNeverPull` or `ImagePullBackOff`.

## 3. Deploy the Pod

```bash
kubectl apply -f deploy/handover-xapp.yaml
kubectl -n ricxapp rollout status deployment/handover-xapp
kubectl -n ricxapp get pods -l app=handover-xapp
```

This creates a Deployment and two Services in the `ricxapp` namespace. Running as a
Pod rather than a container on the host network matters for more than tidiness:

- **Cluster DNS resolves the platform services**, so `service-ricplt-e2mgr-http.ricplt`
  and the Subscription Manager work without host aliases.
- **The Services have a selector**, so their endpoints follow the Pod. A restart or
  reschedule does not need endpoints repaired by hand.
- **`RMR_SRC_ID` names a Service that actually resolves to this Pod.** The Routing
  Manager writes sender-qualified routes; if the xApp announces an identity that does
  not match, sends are dropped **silently and with no error**. This is the single
  easiest thing to get wrong.

## 4. Register with the application manager

Registration is what makes the Routing Manager create routes for the message types
declared in `init/config-file.json`. Without it the xApp starts, but no A1 policy ever
reaches it.

```bash
APPMGR=$(kubectl -n ricplt get svc service-ricplt-appmgr-http -o jsonpath='{.spec.clusterIP}')
CONFIG_JSON=$(python3 -c "import json;print(json.dumps(json.dumps(json.load(open('init/config-file.json')))))")

cat > /tmp/register.json <<EOF
{
  "appName": "handover-xapp",
  "appVersion": "1.0.0",
  "configPath": "",
  "appInstanceName": "handover-xapp",
  "httpEndpoint": "service-ricxapp-handover-xapp-http.ricxapp:8090",
  "rmrEndpoint": "service-ricxapp-handover-xapp-rmr.ricxapp:4560",
  "config": ${CONFIG_JSON}
}
EOF

curl -sS -X POST "http://${APPMGR}:8080/ric/v1/register" \
     -H 'Content-Type: application/json' -d @/tmp/register.json -w '\n%{http_code}\n'
```

Expect `201`. Confirm the application manager took it:

```bash
curl -s "http://${APPMGR}:8080/ric/v1/xapps" | grep -o '"name":"handover-xapp"'
```

The registration is echoed back with the RMR endpoint resolved to the Service name,
which is exactly the identity `RMR_SRC_ID` has to match. The Routing Manager's own
view is in `/db/rt.json`:

```bash
kubectl -n ricplt exec deploy/deployment-ricplt-rtmgr -- cat /db/rt.json | grep handover
```

## 5. Check it is alive

```bash
kubectl -n ricxapp logs -l app=handover-xapp --tail=20
kubectl -n ricxapp exec deploy/handover-xapp -- \
  curl -s localhost:8090/ric/v1/xapp/health
```

Healthy output names the policy type and the nodes it is subscribed to:

```json
{"status":"healthy","policy_type_id":20100,"kpm_enabled":true,
 "subscribed_nodes":["gnb_..."],"nodes_reporting":["gnb_..."],"total_indications":42}
```

If `subscribed_nodes` is empty, no gNB is connected yet. Check the E2 Manager:

```bash
E2MGR=$(kubectl -n ricplt get svc service-ricplt-e2mgr-http -o jsonpath='{.spec.clusterIP}')
curl -s http://${E2MGR}:3800/v1/nodeb/states
```

## 6. Send a handover policy

```bash
A1=$(kubectl -n ricplt get svc service-ricplt-a1mediator-http -o jsonpath='{.spec.clusterIP}')

curl -sS -X PUT "http://${A1}:10000/A1-P/v2/policytypes/20100" \
  -H 'Content-Type: application/json' -d '{
    "name": "handover-command",
    "description": "Direct handover command executed over E2SM-RC",
    "policy_type_id": 20100,
    "create_schema": {
      "$schema": "http://json-schema.org/draft-07/schema#",
      "type": "object",
      "properties": {
        "amf_ue_ngap_id":    {"type": "integer"},
        "target_nr_cell_id": {"type": ["string", "integer"]},
        "plmn":              {"type": "string"},
        "gnb_cu_ue_f1ap_id": {"type": "integer"},
        "e2_node_id":        {"type": "string"}
      },
      "required": ["amf_ue_ngap_id", "target_nr_cell_id", "plmn"],
      "additionalProperties": false
    }
  }'

curl -sS -X PUT "http://${A1}:10000/A1-P/v2/policytypes/20100/policies/ho-1" \
  -H 'Content-Type: application/json' -d '{
    "amf_ue_ngap_id": 1,
    "target_nr_cell_id": "0x000001",
    "plmn": "00101"
  }'
```

The A1 Mediator rejects a `PUT` over a policy type that already exists, so create the
type once. Watch the result:

```bash
kubectl -n ricxapp logs -l app=handover-xapp -f
```

A successful handover logs the control going out and the gNB acknowledging it. A
rejected one reports the reason and answers `ERROR` on A1 rather than claiming success.

## 7. Configuration

Every setting in the README's configuration table can be set as an `env` entry in
`deploy/handover-xapp.yaml`. The ones worth reviewing before a first deployment:

| Variable | Why |
| --- | --- |
| `KPM_SUBSCRIBE` | `true` enables E2SM-KPM subscriptions and the freshness pre-flight. Set `false` if your RAN does not implement E2SM-KPM |
| `PREFLIGHT` | `false` skips the connectivity check and sends regardless |
| `CONTROL_TIMEOUT_S` | How long to wait for the gNB's answer before reporting the handover unconfirmed |
| `POLICY_TYPE_ID` | Change it here **and** in `init/config-file.json`, then re-register |

## Removing it

```bash
kubectl delete -f deploy/handover-xapp.yaml
curl -sS -X POST "http://${APPMGR}:8080/ric/v1/deregister" \
     -H 'Content-Type: application/json' \
     -d '{"appName":"handover-xapp","appInstanceName":"handover-xapp"}'
```

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| Pod `ErrImageNeverPull` | The image is not in containerd's `k8s.io` namespace — step 2 |
| xApp starts but no A1 policy arrives | Not registered with the application manager, so no routes — step 4 |
| `[RMR] SEND FAILED ... state=2` | No route for that message type and meid. Check registration and that the gNB is `CONNECTED` |
| Sends report success but nothing arrives | `RMR_SRC_ID` does not match the Service name the Routing Manager used |
| Subscription accepted by the gNB but never confirmed | The Subscription Manager posts its response to `RMR_SRC_ID` over HTTP. That name must resolve and expose the HTTP port |
| `pre-flight: source gNB is not CONNECTED` | The gNB's E2 agent is not up, or `e2_node_id` in the policy is wrong |
