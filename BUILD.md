# Build and deploy

How to build the handover xApp and deploy it on an O-RAN SC near-real-time RIC the
standard way: onboard the descriptor with `dms_cli` and install the generated Helm chart
into the `ricxapp` namespace. Follows `ric-dep/docs/installation-xapps.rst`.

## What you need

- A running near-real-time RIC with the `ricplt` and `ricxapp` namespaces
- `kubectl` and Helm 3 against that cluster, run with `sudo` (not `sudo -E`) if the
  kubeconfig belongs to root
- Docker, and an image registry the cluster can pull from
- Python 3 with `venv`
- A gNB whose E2 agent connects to the RIC and advertises **E2SM-RC**

## 1. Build and push the image

```bash
docker build -t <registry>/handover-xapp:<tag> .
docker push <registry>/handover-xapp:<tag>
```

Set the same `registry`, `name` and `tag` under `containers[].image` in
`init/config-file.json`. The registry must be a host name with a dot or an IP address
(for example `127.0.0.1:5000`); `localhost` is rejected by the onboarder.

The image carries a seed RMR route table (`init/route.rt`, `RMR_SEED_RT`). RMR needs a route
table before the xApp can register, and the Routing Manager sends the real one only after
registration.

## 2. Start chartmuseum

```bash
docker run -d --name ric-chartmuseum --restart unless-stopped -u 0 -p 8090:8080 \
  -e STORAGE=local -e STORAGE_LOCAL_ROOTDIR=/charts -v $PWD/charts:/charts \
  ghcr.io/helm/chartmuseum:v0.16.2
export CHART_REPO_URL=http://127.0.0.1:8090
```

## 3. Install dms_cli

```bash
git clone https://gerrit.o-ran-sc.org/r/ric-plt/appmgr
git -C appmgr checkout <release-branch>
python3 -m venv venv
venv/bin/pip install ./appmgr/xapp_orchestrater/dev/xapp_onboarder
venv/bin/dms_cli health
```

Use the `appmgr` branch that matches the RIC release.

## 4. Onboard

```bash
cd init
dms_cli onboard --config_file_path=config-file.json --shcema_file_path=schema.json
dms_cli get_charts_list
```

The onboarder validates the descriptor, builds the chart from the `xapp-std` template and
stores it in chartmuseum.

## 5. Install

```bash
sudo bash -c 'cd /tmp && CHART_REPO_URL=http://127.0.0.1:8090 \
  dms_cli install --xapp_chart_name=handover-xapp --version=1.0.0 --namespace=ricxapp'
```

The chart creates:

| Object | Purpose |
| --- | --- |
| Deployment `ricxapp-handover-xapp` | The xApp pod, with health probes on `/ric/v1/xapp/health` |
| `service-ricxapp-handover-xapp-rmr` (4560, 4561) | RMR address: Routing Manager routes, E2 Termination and A1 Mediator messages |
| `service-ricxapp-handover-xapp-http` (8091) | HTTP address: Subscription Manager callbacks, health and status |
| ConfigMaps `-appenv`, `-appconfig` | Environment from the descriptor's `appenv`; the descriptor at `/opt/ric/config` |

On start the xApp registers itself with the App Manager, and the Routing Manager sends its
routes. No Kubernetes object is created by hand.

## 6. Check it

```bash
kubectl -n ricxapp get pods,svc
kubectl -n ricxapp logs deploy/ricxapp-handover-xapp --tail=20
APPMGR=$(kubectl -n ricplt get svc service-ricplt-appmgr-http -o jsonpath='{.spec.clusterIP}')
curl -s http://${APPMGR}:8080/ric/v1/xapps | grep -o '"name":"handover-xapp"'
X=$(kubectl -n ricxapp get svc service-ricxapp-handover-xapp-http -o jsonpath='{.spec.clusterIP}')
curl -s http://${X}:8091/ric/v1/xapp/health
```

If `subscribed_nodes` is empty, no gNB is connected yet:

```bash
E2MGR=$(kubectl -n ricplt get svc service-ricplt-e2mgr-http -o jsonpath='{.spec.clusterIP}')
curl -s http://${E2MGR}:3800/v1/nodeb/states
```

## 7. Create the A1 policy type and send a policy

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
curl -s "http://${A1}:10000/A1-P/v2/policytypes/20100/policies/ho-1/status"
```

Create the policy type once; it stays until the RIC's database is reset.

## Updating and removing

- New image: push a new tag, update `tag` in the descriptor, onboard again, then uninstall
  and install. The pull policy is `IfNotPresent`, so reusing a tag keeps the old image.
- Remove: `dms_cli uninstall --xapp_chart_name=handover-xapp --namespace=ricxapp`. This
  removes the Deployment, the ConfigMaps and both Services.

`deploy/handover-xapp.yaml` is a plain manifest for clusters without `dms_cli`; with it the
xApp must be registered with the App Manager by hand.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `dms_cli onboard`: `'localhost' does not match ...` | The image registry must be a host name with a dot or an IP |
| `Kubernetes cluster unreachable` | Helm found no kubeconfig; run with `sudo`, not `sudo -E` |
| Pod `0/1`, log stops after the RMR banner | No seed route table in the image |
| New code not running | Same image tag reused; use a new tag |
| xApp starts but no A1 policy arrives | Not registered with the App Manager, so no routes |
| Subscription accepted but never confirmed | The Subscription Manager calls back the host in the subscription; it must be the `-http` Service |
| `pre-flight: source gNB is not CONNECTED` | The gNB's E2 agent is not up, or `e2_node_id` in the policy is wrong |
