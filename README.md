# CSV Processor — DevOps Case Study

A Flask web app that parses uploaded CSVs (stock-on-hand format), shows the
rows in the browser, keeps a history of processed files, and archives each
file to S3 where a lifecycle rule ages it into Glacier. It runs as a
two-container pod — nginx + app sharing static assets through an `emptyDir`
volume — deployed by Helm, autoscaled by an HPA, with application config
authored in Ansible, a kops spec describing the AWS cluster it would run on,
and Terraform for the archive bucket.

## Architecture

```mermaid
flowchart LR
    user((Browser)) --> svc["Service<br/>(NodePort dev / LoadBalancer prod)"]
    svc --> nginx
    subgraph pod["Pod — one Deployment, scaled 1–N by HPA"]
        nginx["nginx :80<br/>(stock image)"] -->|"proxy everything else<br/>localhost:8000"| app["Flask app<br/>gunicorn :8000"]
        nginx -.->|"serves /static/ (read-only)"| vol[("emptyDir<br/>static-files")]
        app -.->|"publishes assets<br/>at startup"| vol
    end
    app -->|"boto3 put_object"| s3[("S3 bucket<br/>uploads/")]
    s3 -->|"lifecycle rule<br/>after 30 days"| glacier[("Glacier")]
```

The `emptyDir` is the deliberate centerpiece: containers in a pod share a
network namespace (hence `localhost` proxying) but **not** a filesystem — a
pod-scoped volume mounted into both containers is the k8s-native way to hand
static files from an app container to a web-server container on the same
node. It needs no network storage (explicitly *not* NFS/PVC): the assets are
disposable, republished by the app on every startup.

### How it behaves (sequence view)

Three flows in one pass — one background color per flow:

```mermaid
sequenceDiagram
    autonumber
    participant Op as Operator
    participant An as Ansible
    participant H as Helm
    participant K as K8s API
    participant CA as cluster-autoscaler
    participant AWS as AWS ASGs
    participant U as Browser
    participant N as nginx
    participant A as Flask app
    participant S3 as S3 / Glacier

    rect rgba(77, 163, 255, 0.14)
    note over Op,K: CONFIG FLOW — Ansible authors, Helm deploys
    Op->>An: ansible-playbook playbook.yml
    An->>An: render nginx.conf.j2 + vars/nginx.yml
    An-->>Op: helm/values-nginx.yaml (generated)
    Op->>H: helm upgrade -f values-dev|prod -f values-nginx
    H->>K: apply ConfigMap + Deployment (checksum changed)
    K->>K: rolling restart picks up new config
    end

    rect rgba(61, 200, 120, 0.14)
    note over U,S3: REQUEST FLOW — upload, parse, archive
    U->>N: POST /upload (CSV)
    N->>A: proxy to localhost:8000
    A->>A: parse rows
    A->>S3: put_object uploads/TIMESTAMP-name.csv
    A-->>U: rendered table + history
    U->>N: GET /static/style.css
    N-->>U: served from shared emptyDir (app never sees it)
    S3->>S3: lifecycle rule → Glacier after 30 days
    end

    rect rgba(255, 170, 60, 0.16)
    note over K,AWS: AUTOSCALING FLOW — HPA to ASG, Pending pods as the interface
    K->>K: HPA sees CPU over 70% of requests, raises replicas
    K->>K: new pods Pending (no node capacity)
    CA->>K: watches Pending pods
    CA->>AWS: raise DesiredCapacity on tagged ASG
    AWS->>K: new node joins, pods get scheduled
    end
```

**Config flow (blue).** Ansible **authors** config; Helm **deploys** it;
neither crosses into the other's lane. The checksum step exists because
Kubernetes does not restart pods when a mounted ConfigMap changes — hashing
the rendered config into the pod template makes any config change roll the
Deployment.

**Autoscaling flow (orange).** The two autoscalers never talk to each other —
**Pending pods are the interface**. The cluster-autoscaler discovers which
ASGs it may scale by filtering AWS tags, which is exactly what the
`cloudLabels` on every worker InstanceGroup become:

```yaml
cloudLabels:
  k8s.io/cluster-autoscaler/enabled: "true"          # opt-in flag
  k8s.io/cluster-autoscaler/csv-web.k8s.local: "owned"  # this cluster's claim
```

Control-plane IGs carry no such labels (and are pinned `min=max=1`), so the
autoscaler cannot touch them.

## Repository layout

```
├── app/         Flask app, Dockerfile, entrypoint (publishes static → emptyDir)
├── helm/        Chart at the repo's helm root (see gotcha below) + per-env values
├── kops/        Cluster + InstanceGroup specs, cluster-autoscaler Helm values
├── ansible/     Config-authorship playbook: Jinja2 nginx.conf → helm/values-nginx.yaml
├── terraform/   S3 archive bucket + Glacier lifecycle (the only non-kops infra)
└── data.csv     Sample input (id, product name, price — headerless)
```

## Run it locally (minikube)

Prerequisites: docker, minikube, kubectl, helm, ansible.
(Built/tested with minikube 1.38 / k8s 1.35, helm 3.21, ansible-core 2.17.)

```bash
# 1. Cluster + metrics (HPA has no data source without metrics-server)
minikube start --driver=docker
minikube addons enable metrics-server

# 2. Render application config (Ansible → Helm values)
ansible-playbook ansible/playbook.yml

# 3. Deploy the dev shape
helm install csv-web helm -f helm/values-dev.yaml -f helm/values-nginx.yaml
kubectl rollout status deployment/csv-web

# 4. Use it
kubectl port-forward svc/csv-web 8080:80
# → http://localhost:8080 — upload data.csv, see 751 parsed rows + history
```

No AWS needed: with `app.s3Bucket` empty (the dev default) the app archives
to local disk inside the pod and the UI badge shows `storage: local`.

Watch the HPA react to load (optional):

```bash
kubectl get hpa csv-web --watch &
kubectl run load --rm -it --image=busybox --restart=Never -- \
  /bin/sh -c 'while true; do wget -qO- http://csv-web/ >/dev/null; done'
```

## Run it in the cloud (AWS via kops) — the untested path, honestly labeled

No AWS account was in scope, so **this path is written but has never been
executed**. The kops spec is schema-validated (see caveats) but not
cloud-validated. Steps as they would run:

```bash
# 0. Prereqs: aws CLI with credentials, kops, an SSH keypair

# 1. kops state store (kops keeps cluster desired-state in S3)
aws s3 mb s3://csv-web-kops-state --region us-east-1
export KOPS_STATE_STORE=s3://csv-web-kops-state

# 2. Register the cluster spec and instance groups
kops create -f kops/cluster.yaml
kops create -f kops/instancegroups.yaml
kops create secret --name csv-web.k8s.local sshpublickey admin -i ~/.ssh/id_ed25519.pub

# 3. Preview (kops's equivalent of `terraform plan`), then apply
kops update cluster csv-web.k8s.local            # dry-run: lists every AWS resource
kops update cluster csv-web.k8s.local --yes
kops validate cluster --wait 10m                 # waits for nodes/system pods healthy

# 4. Archive bucket + Glacier lifecycle
terraform -chdir=terraform init && terraform -chdir=terraform apply

# 5. Deploy the app, prod shape (LoadBalancer → ELB, S3 archival on)
ansible-playbook ansible/playbook.yml
helm install csv-web helm -f helm/values-prod.yaml -f helm/values-nginx.yaml
```

S3 write access for the pod: the quick path is an IAM policy on the node role
(kops `spec.additionalPolicies.node` granting `s3:PutObject`/`ListBucket` on
the bucket); the right path at scale is pod-level identity (IRSA-equivalent).
Deliberately left as configuration, not implemented blind.

The cluster-autoscaler ships via the kops addon (`spec.clusterAutoscaler` in
`cluster.yaml`). `kops/cluster-autoscaler-values.yaml` is the equivalent
standalone Helm install, included to make the ASG tag auto-discovery wiring
explicit.

## Design decisions & caveats

**emptyDir, not PVC/NFS.** The shared volume holds regenerable build
artifacts, not data. A PVC would add a persistence guarantee nothing needs;
NFS would add a network hop to serve files that live on the same machine.

**Stock nginx image, no custom build.** Every byte of nginx config is
injected via ConfigMap, so a custom image would carry zero unique content —
one more artifact to build, push, and CVE-patch forever. Config baked into
images is the antipattern here: it forces a rebuild per config change and per
environment, breaking promote-one-artifact-everywhere.

**Ansible is scoped to config authorship — and at this scale, that's
generous.** The playbook renders Jinja2 → a values file and never touches
helm/kubectl. Candidly: for one app with one chart, plain values files in git
would do the same job with one less tool; Ansible is here because the brief
asks for it. The pattern earns its keep when config fans out beyond one
chart or one platform (k8s + VM fleets), when cross-system validation is
needed, or when config ownership sits with a different team than chart
ownership.

**`helm/values-nginx.yaml` is generated but committed — deliberately.** It's
a computed artifact and build hygiene says ignore it; it's committed here so
the repo reads complete without running Ansible and so a fresh clone deploys
top-to-bottom. In a real pipeline it would either be gitignored and rendered
in CI at deploy time, or committed with a CI check that re-runs the playbook
and fails if `git diff` isn't clean — proving the artifact matches its
sources.

**Chart lives at `helm/` directly, not `helm/csv-web/`.** Convention says
`helm/<chart-name>/` (it's what `helm create` scaffolds and what packaged
charts unpack to). With exactly one chart, the nesting was flattened for
simplicity — Helm itself doesn't care (the chart name comes from
`Chart.yaml`) — but be aware it deviates from the layout most reviewers
expect, and it would be restored the moment a second chart appeared.

**kops spec: schema-validated, not cloud-validated.** kops has no offline
lint; its real preview (`kops update cluster` dry-run) needs a state store
and AWS credentials. As a substitute, the spec is validated against the
upstream kops v1alpha2 CRD schemas (vendored in `.vscode/schemas/`, also
wired into VSCode) — which caught a real omission (`iam.legacy` is required)
before submission. What remains untested is what only AWS can test: quotas,
AMI resolution, IAM wiring.

**HPA owns the replica count.** When autoscaling is enabled the Deployment
template omits `replicas` entirely, so a `helm upgrade` never resets what the
HPA scaled. CPU requests are set on both containers — without requests, HPA
utilization math has no denominator and does nothing.

**Non-root + volumes = fsGroup.** The app runs as UID 10001; the pod sets
`securityContext.fsGroup: 10001` so the kubelet chowns the emptyDir before
containers start. (Found the hard way in Docker smoke tests, where fresh
volumes are root-owned.)

**nginx body-size limit is application config.** nginx defaults
`client_max_body_size` to 1 MB, which would 413 large uploads before Flask
(5 MiB cap) ever saw them. The Ansible-rendered config carries `5m` — a real
bug found and fixed through the config chain, not by editing a file in place.

**Known limitation:** archived filenames are timestamped to the second;
two same-named uploads within one second collide. The one-line fix (UUID
suffix) was skipped to keep names human-readable.

**Terraform vs CLI for the lifecycle rule.** The Terraform in `terraform/`
is the IaC answer; the task's wording also admits the one-shot CLI form:

```bash
aws s3api put-bucket-lifecycle-configuration --bucket soh-csv-archive \
  --lifecycle-configuration '{"Rules":[{"ID":"archive-to-glacier","Status":"Enabled",
  "Filter":{"Prefix":"uploads/"},"Transitions":[{"Days":30,"StorageClass":"GLACIER"}]}]}'
```

## If this were greenfield in 2026

A managed control plane (EKS) instead of kops — the entire 3-AZ etcd-quorum
design in `kops/` is what the EKS fee makes disappear; one IaC tool owning
all infrastructure; GitOps (Argo CD/Flux) for delivery; config as plain
values files. The stack above demonstrates the requested tools with strict
ownership boundaries — kops owns the cluster, Terraform owns non-cluster AWS,
Ansible authors config, Helm deploys — and those boundaries, not the tool
count, are what keep a multi-tool estate operable.
