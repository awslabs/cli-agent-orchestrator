# One cao-server, execution-only runners on Kubernetes (#745, experimental)

One central `cao-server` serves every agent, and runs none. Agents run in a pool
of identical runner pods, each running `cao-runner`: tmux plus the provider CLI,
and **no `cao-server`**. A runner dials out to the server, runs the server's
terminal operations against its own tmux, and streams the pane output back.
Any agent can delegate work to another; the new agent lands on another runner.

| Component | Kind | Runs | Storage |
|---|---|---|---|
| `cao-server` | StatefulSet, 1 replica, ClusterIP Service | API, database, orchestration, status detection | RWO claim (SQLite, locks, FIFOs) |
| `cao-runner` | Deployment, N replicas, one per node | `cao-runner` + tmux + one agent | shared RWX workspace |

With 1 or 10 runners there is still exactly one `cao-server` process.
[Remote runners](../../../../docs/remote-runners.md) is the reference for
configuration, failure outcomes, restart behaviour, security and known limits.

## Layout

```
base/              cluster-neutral: any conformant cluster
  server.yaml        cao-server StatefulSet and its ClusterIP Service
  runners.yaml       the runner pool (required anti-affinity, one terminal each)
  networkpolicy.yaml default-deny, then only the paths below
  workspace.yaml     the RWX workspace claim (no storage class)
overlays/kind/     a local test cluster: hostPath workspace, cleartext ws://
overlays/eks/      EKS Auto Mode: EFS workspace, gp3 state, wss://, Pod Identity
  iac/               CloudFormation for the AWS side (VPC, cluster, EFS, IAM, ECR)
  nodepool-arm64.yaml  Graviton nodes, applied by deploy.sh for CAO_ARCH=arm64
overlays/eks-sandbox/  overlays/eks with each runner in a Nitro Sandbox
```

The base names no storage class, registry or model provider, and does not
choose a transport: its runners point at the hub with a cleartext `ws://` URL,
which they refuse until an overlay either opts into cleartext explicitly or
serves `wss://`. An overlay supplies all of these. `overlays/kind` is for local testing
only; `overlays/eks` runs it on EKS Auto Mode (see [Run it on EKS Auto Mode](#run-it-on-eks-auto-mode)).

What an overlay must decide:

| Concern | Base | `overlays/kind` | `overlays/eks` |
|---|---|---|---|
| Workspace (RWX) | claim, no class | hostPath PV on a shared host dir | EFS access point (static PV) |
| Server state (RWO) | claim, no class | the cluster default | gp3 (`cao-gp3`, Auto Mode's EBS driver) |
| Runner to hub transport | `ws://`, refused off loopback | `CAO_RUNNER_ALLOW_INSECURE=1` | `wss://`, the hub serves TLS (see [Transport](#transport)) |
| Image | `cao-server:dev` | built and `kind load`ed by `deploy.sh` | built and pushed to the stack's ECR repository |
| Provider settings and credentials | optional `cao-provider-env` ConfigMap, `cao-provider-credentials` Secret | none (bring your own) | Bedrock through EKS Pod Identity, runners only |

## Network paths

`networkpolicy.yaml` denies everything, then allows:

| From | To | Why |
|---|---|---|
| runner | `cao-server:9891` | the execution channel; only runner pods may reach it |
| runner | `cao-server:9889` | the agents' in-session `cao-mcp-server` calling the API |
| runner | public `:443` (not private, carrier-grade NAT `100.64.0.0/10` or link-local addresses) | the model provider |
| every pod | cluster DNS | name resolution |

Every container runs with `allowPrivilegeEscalation: false` and all Linux
capabilities dropped; tmux and the provider CLIs need none.

Nothing reaches a runner: it has no inbound interface and no Service. Neither
the API port (9889) nor the hub port (9891) is exposed outside the cluster: no
Ingress, LoadBalancer or NodePort. Reach the API with `kubectl port-forward`.

Two cluster requirements. The network plugin must enforce NetworkPolicy, or
these objects are accepted and silently ignored: kind's default CNI (kindnet)
enforces them, and on EKS the VPC CNI's network policy agent must be enabled
(in Auto Mode, a ConfigMap that `overlays/eks/deploy.sh` applies first).
And the DNS rule selects pods labelled `k8s-app: kube-dns` in `kube-system`
(CoreDNS's usual label); patch `allow-dns` in your overlay if your cluster's DNS
differs, since under default-deny no pod could resolve `cao-server` otherwise.
The manifests name services without the cluster's DNS domain
(`cao-server.cao-remote.svc`), so they work whatever that domain is.

## Transport

`ws://` is cleartext: the runner token and every frame (agent input, pane
output) cross the network unencrypted. A runner refuses a `ws://` URL to
anything but loopback unless `CAO_RUNNER_ALLOW_INSECURE=1` is set; only the kind
overlay sets it. The hub logs a warning when it serves cleartext on an address
other than loopback.

Elsewhere, serve `wss://`: mount a certificate and key into `cao-server` and
set `CAO_RUNNER_TLS_CERT` / `CAO_RUNNER_TLS_KEY`, point the runners at
`wss://cao-server.cao-remote.svc:9891`, and give them the CA with
`CAO_RUNNER_CA_FILE`. The hub terminates TLS itself; a service mesh is
optional.

## Credentials

- **Runner token.** One shared bearer token in the `cao-runner-token` Secret,
  mounted as a file (`CAO_RUNNER_TOKEN_FILE`) into the server and every runner.
  It authenticates runners to the hub, nothing else: it is not an API
  credential, and neither is accepted in place of the other.
- **No API authentication in this phase.** With `terminal.backend=remote`,
  `cao-server` refuses to start when API authentication is configured
  (`CAO_AUTH_LOCAL_TOKEN` or an identity provider), because agents and runners
  have no credential to send yet. With auth off, any pod that can reach
  `cao-server:9889` has full control of every terminal. The API must stay
  inside the cluster, and the NetworkPolicy above is then its only protection:
  it protects the API only when the cluster's CNI enforces NetworkPolicy (see
  the cluster requirements above).
- **Provider credentials** go only to runner pods (the server runs no agent),
  through the optional `cao-provider-env` ConfigMap and
  `cao-provider-credentials` Secret, or a workload identity.

Runners and every agent on them are one trust domain: agents run as the
runner's user and can read the mounted runner token. Do not mix tenants on one
deployment.

## Run it locally on kind

```bash
mkdir -p ~/cao-kind/workspace
sed "s|<host-workspace-dir>|$HOME/cao-kind/workspace|" \
  examples/cao-clusters/kubernetes/remote-runners/overlays/kind/kind-config.yaml > /tmp/kind.yaml
kind create cluster --config /tmp/kind.yaml
examples/cao-clusters/kubernetes/remote-runners/overlays/kind/deploy.sh cao-remote
```

`deploy.sh` builds the image from this checkout, loads it into kind, mints the
runner token once, and applies the overlay. Check that the two runners are on
different nodes and connected:

```bash
kubectl --context kind-cao-remote -n cao-remote get pods -o wide
kubectl --context kind-cao-remote -n cao-remote exec cao-server-0 -- curl -s localhost:9889/runners
```

Without a model provider, `mock_cli` exercises the whole path (placement, input,
output, status, inbox):

```bash
kubectl --context kind-cao-remote -n cao-remote exec cao-server-0 -- \
  curl -s -X POST 'localhost:9889/sessions?agent_profile=developer&provider=mock_cli&working_directory=/home/cao/workspace'
```

To run `claude_code` on Amazon Bedrock, give the runners its settings and
credentials. The values below are only a sample:

```bash
kubectl --context kind-cao-remote -n cao-remote create configmap cao-provider-env \
  --from-literal=CLAUDE_CODE_USE_BEDROCK=1 --from-literal=AWS_REGION=us-east-1
kubectl --context kind-cao-remote -n cao-remote create secret generic cao-provider-credentials \
  --from-env-file=<file with AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN>
kubectl --context kind-cao-remote -n cao-remote rollout restart deployment/cao-runner
```

## Run it on EKS Auto Mode

`overlays/eks/iac/cfn-auto-mode.yaml` creates the AWS side in one stack: a
two-AZ VPC with one NAT gateway, an EKS Auto Mode cluster with Secrets
encrypted by KMS, the EFS workspace (NFS only from the cluster's nodes), the
Bedrock role the runners assume through EKS Pod Identity, and a private ECR
repository. `overlays/eks/deploy.sh` then builds and pushes the image, when
the repository has no image with its tag yet, and applies the overlay. It
needs `aws`, `git`, `kubectl`, `openssl`, `python3` and `sha256sum`, and
`docker` only when it builds the image: a re-run whose image is already
pushed needs no docker.

```bash
export AWS_REGION=ap-southeast-2
aws cloudformation deploy \
  --template-file examples/cao-clusters/kubernetes/remote-runners/overlays/eks/iac/cfn-auto-mode.yaml \
  --stack-name cao-remote --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ClusterName=cao-remote PublicAccessCidrs=<your-ip>/32
examples/cao-clusters/kubernetes/remote-runners/overlays/eks/deploy.sh cao-remote
```

- **Kubernetes API endpoint:** public, limited to `PublicAccessCidrs` and
  authenticated by IAM; the stack grants cluster admin to whoever deploys it.
  If your outbound address changes between connections (a corporate egress
  pool), list each range it uses. The CAO API and the hub stay ClusterIP:
  reach the API with `kubectl port-forward`.
- **Transport:** `deploy.sh` makes a CA for this purpose, signs the hub's
  certificate with it and discards the CA key. The server gets the certificate
  and key (`cao-hub-tls` Secret), the runners only the CA certificate
  (`cao-hub-ca` ConfigMap). The CA has keyUsage and the certificate names
  `cao-server.cao-remote.svc`, as the strict X.509 checks of Python 3.13 and
  later require. Each run checks what is in the cluster and issues both anew
  if either is missing, the certificate does not pass those checks against the
  CA (material from an earlier `deploy.sh` whose CA had no keyUsage does not),
  or it expires within 30 days. A hash of both is in the server and runner
  pod templates, so new material rolls them, also on the run after a failed
  one. To rotate, delete `cao-hub-tls` and run `deploy.sh` again.
- **Image updates:** the default tag is the commit plus a digest of the files
  the image is built from, and the repository's tags are immutable, so a
  re-run with the same files reuses the pushed image. The OS packages the build
  upgrades are not in that digest: to take package fixes published since the
  last build, run with `CAO_IMAGE_REBUILD=1`, which builds a new image from
  a fresh base pull with no cached layers, pushes it and rolls the pods onto it.
  Later runs without it (a TLS rotation, a model change) keep that rebuilt
  image while the files are the same, instead of going back to the image from
  before the rebuild; a change to the files builds a new image as usual. To
  run a different pushed image, set `CAO_IMAGE_TAG` to its tag. The image is
  built for one architecture, so the default tag ends with it (`-amd64`,
  `-arm64`) and a rebuild suffix follows that; `CAO_IMAGE_TAG` is used as
  given, so name the architecture in it yourself. Its platform is not
  checked. With `CAO_EKS_SANDBOX=1`, whose default architecture is arm64,
  `deploy.sh` refuses a set `CAO_IMAGE_TAG` unless `CAO_ARCH` is set too.
  Images pushed before tags named an architecture are amd64.
- **Architecture:** `CAO_ARCH=amd64` or `arm64` sets the image's platform and
  the `kubernetes.io/arch` node selector of the server and the runners alike.
  The default is amd64, except with `CAO_EKS_SANDBOX=1`, where it is arm64
  (see [Run the runners in Nitro Sandboxes](#run-the-runners-in-nitro-sandboxes)). Auto Mode's built-in `general-purpose` node pool launches
  amd64 nodes only, and the `system` pool, which has arm64, is tainted for
  cluster add-ons ([built-in node pools](https://docs.aws.amazon.com/eks/latest/userguide/set-builtin-node-pools.html)),
  so for arm64 `deploy.sh` first applies `nodepool-arm64.yaml`: a `cao-arm64`
  node pool on the `default` NodeClass, on-demand, Graviton C, M and R
  families with 4 to 32 vCPUs, which consolidates only empty nodes.
- **Runner memory:** on plain EKS a runner requests 1Gi and may use up to
  `CAO_RUNNER_MEMORY` (default 2Gi; whole Mi or Gi, at least the 1Gi request;
  before this, a 768Mi request and a 3Gi limit, so set `CAO_RUNNER_MEMORY=3Gi`
  to keep the old ceiling).
  On a cao-runner pod (measured on Graviton), an idle `claude_code` agent holds
  about 600 MiB, and an agent cloning a repository, installing it and running
  its tests peaked near 1.5 GiB. The scheduler packs nodes by the request, and
  the limit lets a runner burst above it while the node has room; above the
  limit the runner's processes are OOM-killed. In a Nitro Sandbox a limit above the
  request does not help, see *Sizing* below.

  > **Upgrading:** the plain-EKS ceiling is now 2Gi, down from 3Gi. The
  > measurements above were Python and Node work on this repository; heavier
  > work, such as large compiles or several test workers at once, can pass
  > 2 GiB. If your agents may, set `CAO_RUNNER_MEMORY=3Gi` before running the
  > new `deploy.sh`, or a runner that fit before is OOM-killed.
- **Building on another host:** the image is built by the daemon `docker`
  talks to. On an amd64 machine without arm64 emulation, build arm64 on an
  arm64 host over ssh with `DOCKER_HOST=ssh://<user>@<host>`. The build,
  the registry login and the push all go to that daemon, which therefore
  needs to reach ECR, and the registry token passes to it for the push. The
  login and push use a private docker config, which has no contexts, so
  `deploy.sh` resolves the selected context (`DOCKER_CONTEXT`, or the current
  one) once, exports its endpoint as `DOCKER_HOST` and unsets
  `DOCKER_CONTEXT`. An explicit `DOCKER_HOST` is kept, as docker itself
  prefers it. A `tcp://` context, whose TLS settings would be lost, is
  refused before anything is built or applied. Set `DOCKER_HOST` (and `DOCKER_TLS_VERIFY`,
  `DOCKER_CERT_PATH`) for such a daemon.

  ```bash
  DOCKER_HOST=ssh://<user>@<arm64-host> CAO_ARCH=arm64 \
    examples/cao-clusters/kubernetes/remote-runners/overlays/eks/deploy.sh cao-remote
  ```
- **Model:** `claude_code` on Bedrock, model `CAO_BEDROCK_MODEL` (default
  `global.anthropic.claude-sonnet-4-6`, the global cross-Region inference
  profile: the region you deploy in serves it, and Bedrock may process
  requests in any commercial region; for data residency set a geographic
  profile such as `us.`, `eu.` or `au.anthropic.claude-sonnet-4-6`). Of the CAO
  pods, only the runners get AWS credentials, and those allow only invoking the
  models `BedrockModelPattern` names (default Anthropic Claude) and reading the
  model catalogue. Activate model access for the account once, as an
  administrator, before the first run; the runners cannot subscribe to a model.
  The EFS CSI driver has its own roles, for EFS only. Changing the model in
  `deploy.sh` rolls the runners; agents already running keep their model.
- **Workspace:** the EFS access point pins every client to uid/gid 1000 under
  `/cao-workspace`. The volume mounts with the `iam` option, as the EFS CSI
  driver's node role (Pod Identity on `efs-csi-node-sa`), whose policy lets it
  mount and write only through the workspace access point. The file system
  policy allows nothing to clients without IAM, and denies every mount
  without an access point or without TLS, whatever an identity policy
  allows. It also denies root access, which squashes root rather than
  refusing the mount: UID 0 on the client is mapped to a user with limited
  permissions (through the workspace access point, every request runs as
  uid/gid 1000 regardless). It cannot limit mounts to the node role: EFS
  enforces only a few condition keys for NFS clients, and none of them names
  the principal. So any principal of this account whose own IAM policy grants
  EFS client actions (`elasticfilesystem:ClientMount`, `ClientWrite`) can
  still mount through an access point of this file system, including the
  workspace one (there as uid/gid 1000 under `/cao-workspace`; through
  another access point as whatever that access point sets). Whoever can run
  pods as `efs-csi-node-sa` in `kube-system` (a cluster admin) can use the
  node role. TLS is the EFS CSI driver's default, and the file system policy
  refuses a mount without it.

  **Upgrading a stack from before the file system policy:** as soon as the
  stack update applies the policy, mounts made without `iam` (every mount
  until then) are anonymous and lose access, so the workspace is unavailable
  to running agents until the driver's node pods are restarted (Pod Identity
  gives a pod its credentials when it starts) and the runner pods are
  recreated, which remounts the workspace with `iam`. Update when no agent
  runs, and right after the stack update (step 5 of the log group upgrade
  below, if that applies) run:

  ```bash
  kubectl -n kube-system rollout restart daemonset efs-csi-node
  kubectl -n kube-system rollout status daemonset efs-csi-node --timeout=300s
  kubectl -n cao-remote rollout restart deployment/cao-runner
  kubectl -n cao-remote rollout status deployment/cao-runner --timeout=600s
  examples/cao-clusters/kubernetes/remote-runners/overlays/eks/deploy.sh <stack>
  ```

  The explicit runner restart is what guarantees the remount: `deploy.sh`
  applies the manifests and rolls the runners only when their pod template
  changes (a new image, TLS material or provider settings). Running
  `deploy.sh` first is fine too, but restart the runners after it either
  way.
- **Auto Mode and NetworkPolicy:** cluster DNS runs on each node at the `.10`
  address of the service range, not in CoreDNS pods, and Pod Identity's agent
  answers on `169.254.170.23:80`. The overlay allows exactly those two, on top
  of the base policy. The service range is pinned in the stack so the DNS
  address is known. As everywhere in Kubernetes, NetworkPolicy does not stop a
  pod from reaching its own node, so a runner can reach its node's kubelet
  port; the kubelet requires authentication, and runners mount no service
  account token.
- **Cost:** the control plane, the nodes, the NAT gateway and EFS bill while the
  stack exists. `aws cloudformation delete-stack --stack-name cao-remote`
  removes everything, including the image repository's images and the
  control-plane log group (`/aws/eks/<ClusterName>/cluster`, kept 30 days
  while the stack exists); delete the `cao-remote` namespace first so Auto
  Mode releases its volumes and nodes. The stack declares that log group, so
  creating it fails while a group of that name exists, for example one left
  by an earlier cluster of the same name.
- **Upgrading a stack created before the template declared the log group:**
  its cluster already created the group, so the update cannot create it.
  Import it into the stack first, which keeps its logs. With `STACK` and
  `CLUSTER` set to the stack and its `ClusterName`:

  1. Save the deployed template. For a stack created from this (YAML)
     template, `--output text` prints the YAML as it was deployed; for a
     JSON template, use `--output json > deployed.json` instead.

     ```bash
     aws cloudformation get-template --stack-name "$STACK" \
       --template-stage Original --query TemplateBody --output text > deployed.yaml
     ```

  2. Edit `deployed.yaml`: add the `ClusterLogGroup` resource under
     `Resources`, exactly as `iac/cfn-auto-mode.yaml` defines it (with its
     `DeletionPolicy` and `UpdateReplacePolicy`), and change nothing else.
  3. Create the import change set, and check that its only change is
     `Import` of `ClusterLogGroup`:

     ```bash
     aws cloudformation create-change-set --stack-name "$STACK" \
       --change-set-name import-cluster-log-group --change-set-type IMPORT \
       --resources-to-import "[{\"ResourceType\":\"AWS::Logs::LogGroup\",\"LogicalResourceId\":\"ClusterLogGroup\",\"ResourceIdentifier\":{\"LogGroupName\":\"/aws/eks/$CLUSTER/cluster\"}}]" \
       --template-body file://deployed.yaml \
       --parameters ParameterKey=ClusterName,UsePreviousValue=true \
         ParameterKey=KubernetesVersion,UsePreviousValue=true \
         ParameterKey=VpcCidr,UsePreviousValue=true \
         ParameterKey=ServiceIpv4Cidr,UsePreviousValue=true \
         ParameterKey=PublicAccessCidrs,UsePreviousValue=true \
         ParameterKey=BedrockModelPattern,UsePreviousValue=true \
       --capabilities CAPABILITY_NAMED_IAM
     aws cloudformation wait change-set-create-complete --stack-name "$STACK" \
       --change-set-name import-cluster-log-group
     aws cloudformation describe-change-set --stack-name "$STACK" \
       --change-set-name import-cluster-log-group \
       --query 'Changes[].ResourceChange.[Action,LogicalResourceId,ResourceType]' --output text
     ```

  4. Execute it, wait, and set the retention: an import keeps the group's
     current retention.

     ```bash
     aws cloudformation execute-change-set --stack-name "$STACK" \
       --change-set-name import-cluster-log-group
     aws cloudformation wait stack-import-complete --stack-name "$STACK"
     aws logs put-retention-policy --log-group-name "/aws/eks/$CLUSTER/cluster" \
       --retention-in-days 30
     ```

  5. Update the stack with the new template. `aws cloudformation deploy`
     keeps the current value of every parameter not overridden; then follow
     the workspace upgrade above.

     ```bash
     aws cloudformation deploy --stack-name "$STACK" \
       --template-file examples/cao-clusters/kubernetes/remote-runners/overlays/eks/iac/cfn-auto-mode.yaml \
       --capabilities CAPABILITY_NAMED_IAM
     ```

  Alternatively, delete the group before the update
  (`aws logs delete-log-group --log-group-name /aws/eks/<ClusterName>/cluster`),
  which loses its logs, or delete and recreate the stack.

## Run the runners in Nitro Sandboxes

`CAO_EKS_SANDBOX=1` makes `deploy.sh` apply `overlays/eks-sandbox`: the EKS
overlay with each runner pod in its own
[Nitro Sandbox](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing.html)
(`runtimeClassName: isolated-sandbox`), a lightweight VM with its own kernel,
isolated by the Nitro hypervisor. Only the runners go into sandboxes;
`cao-server` stays an ordinary pod. But the sandbox also sets `CAO_ARCH=arm64`
by default (see *Architecture* below), and the server follows `CAO_ARCH` too.
Unless you set `CAO_ARCH=amd64`, enabling the sandbox moves `cao-server` to an
arm64 image on the `cao-arm64` node pool, so the pod is replaced on a new node.
The build then needs a docker daemon that can build arm64 images. Without the
variable, `deploy.sh` renders the plain EKS
overlay as before, with two changes: the default image tag now ends with the
architecture, and the runner's memory moved from a 768Mi request and a 3Gi
limit to a 1Gi request and a 2Gi limit, which `CAO_RUNNER_MEMORY` sets (see
*Runner memory* above).

```bash
CAO_EKS_SANDBOX=1 examples/cao-clusters/kubernetes/remote-runners/overlays/eks/deploy.sh cao-remote
```

It needs Kubernetes 1.36 or later, the `aws-efs-csi-driver` add-on 3.5.0
or later, and the stack's `WorkspaceMountTargetIpA` and `WorkspaceMountTargetIpB`
outputs (a stack from before them needs an update with this template).
`deploy.sh` reads all of them and refuses before it builds or applies
anything otherwise. The stack's default `KubernetesVersion`
is 1.37, and a new cluster gets the add-on's default version, which is above
3.5.0.

**What it protects:** the runners are where model-driven commands run. In a
sandbox, a container escape or a kernel exploit in a runner reaches that
runner's VM, not the node, the server or another runner. This is isolated
mode: the node is trusted, and `kubectl exec`, logs and the exec readiness
probe work as before.

**What it does not:**

- A runner still holds its Bedrock credentials. Pod Identity works inside the
  sandbox, so code in the runner can call Bedrock as the runner, within the
  role's model pattern.
- A runner's output still reaches the server. Pane output streams to the hub,
  and a runner reaches the CAO API on 9889, which the agents' MCP servers use
  and which has no API authentication under the remote backend. Code in a
  runner can therefore drive the API like any agent.
- The workspace is still shared. Every runner mounts the same EFS workspace,
  so code in one runner can read and change what the others work on.
- Egress is still NetworkPolicy's job (see [Network paths](#network-paths)):
  the sandbox adds no network restriction. Network policies are enforced on
  the node, outside the sandbox, so the sandbox cannot turn them off. `sandbox.amazonaws.com/network-isolated`
  would remove the network device, and with it Bedrock, EFS and the hub, so it
  is not used.
- Not confidential mode: whoever administers the cluster or its nodes can
  still exec into a runner, read its logs and change what it runs.
- No Cedar policy is attached (isolated pods need none). One would pin what
  the sandbox admits, and is a follow-up: it must be generated with
  `--with-pod-identity`, or the Pod Identity token is not written into the
  sandbox and every Bedrock call fails
  ([Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-metadata-credentials.html)).

**Architecture:** with `CAO_EKS_SANDBOX=1`, `CAO_ARCH` defaults to `arm64`.
Graviton has one thread per core, so a sandbox's 2 vCPUs are 2 whole cores;
on instances with two threads per core, core scheduling keeps two sandboxes
off one core's threads and roughly halves the compute available to them. Set
`CAO_ARCH=amd64` to run the sandboxes on the `general-purpose` pool instead.
The `cao-arm64` node pool lists only Graviton families that support Nitro
Sandboxes (EC2 User Guide,
[supported instance types](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nitro-sandboxes.html#nitro-sandboxes-considerations)),
and its 4 to 32 vCPUs leave out the sizes that list excludes (`medium`,
`metal`) and the large multi-NUMA ones Auto Mode does not put sandboxes on.

On either pool, Auto Mode itself picks an instance type that supports Nitro
Sandboxes for a pod with `runtimeClassName: isolated-sandbox`: "Auto Mode
provisions a compatible node and runs the pod in a sandbox"
([isolated mode](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-isolated-setup.html)).
The `cao-arm64` pool exists only because `general-purpose` launches amd64
nodes alone, not to restrict instance types for the sandbox. When Auto Mode
cannot provision a sandbox node (a FIPS NodeClass, a GPU or Neuron AMI, a
multi-NUMA or not yet validated instance type, or, for now, the r5a, r5ad
and m5ad types), the runner stays `Pending`
([Auto Mode sandbox provisioning constraints](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-limitations.html));
`kubectl -n cao-remote describe pod` and `kubectl get nodeclaims` show why.
The amd64 sandbox path (`CAO_EKS_SANDBOX=1 CAO_ARCH=amd64`) has not been run
on a live cluster; the live test used arm64.

**The workspace mount:** in a sandbox the EFS mount is made inside the
VM, which terminates TLS to the mount target itself
([storage](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-storage.html)),
so the NFS connection is the runner's own traffic, and the base
default-deny would refuse it. `overlays/eks-sandbox` adds one rule to
`runner-egress`: TCP 2049 to the stack's two mount targets, as a `/32`
each, which `deploy.sh` renders from the stack's outputs. Nothing else on
2049 is reachable. The mount targets' security group admits 2049 from the
cluster security group; the default NodeClass gives pods no security
groups of their own, so a runner's traffic carries the node's. On a live
cluster the workspace mounted through this rule alone, and a sandboxed pod
without it got no working mount; `efs-utils` in the guest needed nothing
beyond 2049, since the file system's DNS name resolves to the mount target
in the runner's zone.

**Sizing:** the VM is sized from the pod's requests when it boots and cannot
be resized, so the runner's limits equal its requests. A larger limit gives
the guest nothing: a pod requesting 1Gi with a 4Gi limit booted with 1.13 GiB
of `MemTotal`. The `isolated-sandbox` RuntimeClass adds 256Mi and one
`eks.amazonaws.com/nitro-sandbox` to every pod's requests and limits for the
sandbox itself, so a 2Gi runner takes 2304Mi of a node:

| Resource | Request and limit | Why |
|---|---|---|
| CPU | `2` | Two whole cores on Graviton. On two-thread instances, ask in multiples of two. |
| Memory | `2Gi` (`CAO_RUNNER_MEMORY`) | Measured in a sandbox: an agent at work peaked near 1.5 GiB, and this repository's test suite on 2 workers at 1.3 GiB, which was OOM-killed at 512Mi, 768Mi and 1Gi. Set `CAO_RUNNER_MEMORY` (whole Mi or Gi) for heavier or lighter work; in a sandbox it sets the request and the limit. |
| Ephemeral storage | `4Gi` | kubelet cannot measure what is written inside the VM (the `~/.cao` emptyDir, the writable layer), so it is requested explicitly. |

The `ephemeral-storage` request also bounds the sandbox's writable disk: the
container's writable layer and the `~/.cao` emptyDir. On a live cluster,
`~/.cao` in a sandboxed runner had 3.8G free. Large installs need a larger
request.

A runner per node is preferred, not required: two sandboxes on one node share
no kernel, so a pool larger than the node count still schedules. The rollout
surges one runner and keeps every runner until its replacement is ready
(`maxSurge: 1`, `maxUnavailable: 0`); the base cannot surge, because with
required anti-affinity a surge pod has no node to go to. An old runner stops
as described in [Rollouts](#rollouts). The node caps (at
most 5 sandboxes per node vCPU, and sandbox vCPUs at most 5 times the node's)
are above what these requests let the scheduler place. CPU, not memory,
then decides how many runners a node holds: a `c6g.xlarge` (4 vCPUs) fits one
2-vCPU runner beside the node's own pods, a `c6g.2xlarge` three.

**Per-pod limits:** set as `sandbox.amazonaws.com/` annotations on the runner
pod template (on the Deployment's own metadata they would be ignored), read
once when a pod is created
([resource isolation](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-resource-isolation.html)):

| Annotation | Default | Here | Why |
|---|---|---|---|
| `dns-packets-per-second` | 100 | 512 (the maximum) | Each lookup goes through the pod's DNS search path, A and AAAA, so one name can cost about ten queries, and an agent's install step looks up many. |
| `ingress-bandwidth`, `egress-bandwidth` | 100M | 1G | The NFS mount of the EFS workspace runs inside the sandbox, so every workspace file read and write counts. |
| `ingress-packets-per-second`, `egress-packets-per-second` | 1500 | 15000 | Raised with the bandwidth: they are separate token buckets, and raising one alone has no effect. |
| `conntrack-limit` | 4096 | 4096 | Set to show it was chosen: one hub connection, the NFS mount and the agent's HTTPS connections fit, and one runner cannot fill the node's table. |
| `overlay-disk-bandwidth` | 400M (about 50 MBps) | 1G (about 125 MBps) | The overlay disk backs the container's writable layer and the `~/.cao` emptyDir, where an agent's package caches and tool installs land. The page gives no maximum. |
| `overlay-disk-iops` | 1500 | 3000 | Raised with the bandwidth, for the many small files an install writes. |

Verified on a live cluster: runners start with both values, and a 1 GiB
`dd ... conv=fsync` to `~/.cao` ran at 139-160 MB/s (the default allows about
50 MBps; the excess over 125 MBps is the token bucket's initial burst).

**Upgrading an existing stack:** `aws cloudformation deploy` keeps the
current value of every parameter not overridden, so an existing stack stays
on its version until you change it. EKS upgrades one minor version at a time,
and Auto Mode then replaces the nodes. With `STACK` and `CLUSTER` set, step
through each version (from 1.35: 1.36, then 1.37); follow the stack upgrades
above first if they apply:

```bash
for version in 1.36 1.37; do
  aws cloudformation deploy --stack-name "$STACK" \
    --template-file examples/cao-clusters/kubernetes/remote-runners/overlays/eks/iac/cfn-auto-mode.yaml \
    --capabilities CAPABILITY_NAMED_IAM --parameter-overrides "KubernetesVersion=${version}"
done
```

If `deploy.sh` reports an `aws-efs-csi-driver` add-on older than 3.5.0, update
the add-on to the default for the cluster's version, then restart the
driver's node pods as in the workspace upgrade above:

```bash
EFS_VERSION="$(aws eks describe-addon-versions --addon-name aws-efs-csi-driver \
  --kubernetes-version "$(aws eks describe-cluster --name "$CLUSTER" --query cluster.version --output text)" \
  --query 'addons[0].addonVersions[?compatibilities[0].defaultVersion].addonVersion | [0]' --output text)"
aws eks update-addon --cluster-name "$CLUSTER" --addon-name aws-efs-csi-driver \
  --addon-version "$EFS_VERSION" --resolve-conflicts OVERWRITE
aws eks wait addon-active --cluster-name "$CLUSTER" --addon-name aws-efs-csi-driver
```

**Verified on a live cluster** (EKS 1.37, Auto Mode, arm64, with `deploy.sh`
at commit `8684704b`): the arm64 image built on a remote daemon; inside a
sandbox, the pause process reaps orphans with `shareProcessNamespace`; a
runner reaches cluster DNS at the `.10` address and Pod Identity under the
NetworkPolicy; the EFS `iam` mount works, owned by uid/gid 1000; the
workspace mounts with only the 2049 rule and not without it; runners spread
across nodes, scale past the node count, and reconnect to the hub after a
rollout and after a pod is deleted. Auto Mode picked `c6g.xlarge` for
`cao-arm64`. A sandboxed runner was Ready about 30 seconds after creation on
an existing node, and about 70 seconds when a new node was needed.

Also verified on 2026-12-04 at `a903311d` (EKS 1.37, Auto Mode, arm64): the
runner memory, a sandboxed runner at a 2Gi request and limit (2304Mi with the
overhead, 2.1 GiB of `MemTotal` in the guest) and a plain runner at a 1Gi
request with a 2Gi limit, or 3Gi with `CAO_RUNNER_MEMORY=3Gi`; a `claude_code`
agent creating a venv and installing a package peaked at 686 MiB in the guest;
the overlay-disk limits above; and a re-run whose image is already pushed, with
no docker on the PATH, which built nothing and rolled nothing.

**Still to confirm:**

- The amd64 sandbox path (`CAO_EKS_SANDBOX=1 CAO_ARCH=amd64` on the
  `general-purpose` pool), on a live cluster.
- Which identity the in-guest EFS `iam` mount presented on a live cluster.
  AWS documents it: the guest signs with the credentials of the EFS CSI node
  DaemonSet's service account (`efs-csi-node-sa`) through Pod Identity, and
  falls back to the node's instance role only when that service account has
  no Pod Identity association; the runner pod's own service account is not
  used ([storage](https://docs.aws.amazon.com/eks/latest/userguide/sandboxing-storage.html)).
  The stack associates `efs-csi-node-sa` with its own role, so the mount
  should use that role. The mount worked live, but which role it presented
  was not checked.

## Placement

A runner announces how many terminals it hosts (`CAO_RUNNER_MAX_TERMINALS`, one
here), whether it takes unclaimed work, and optionally session names only it may
host (`CAO_RUNNER_CLAIMS`, with `CAO_RUNNER_RESERVED_SESSIONS` on the server so
nobody else takes them). This example sets no claims: every runner is
identical, and a new terminal goes to a runner already hosting its session if
that one has room, otherwise to any runner with room. With one terminal per
runner, an agent's `assign` therefore starts the new agent in another pod. A
create waits up to `CAO_RUNNER_PLACEMENT_TIMEOUT` for room, then fails with
`503`; scale the Deployment for more concurrent agents (at most one runner per
node with the required anti-affinity; with `CAO_EKS_SANDBOX=1` runners spread
across nodes but can share one).

## Rollouts

A rollout, a scale-down or a deleted pod stops runners with SIGTERM. A runner
then reports not ready at once, takes no new terminal, closes its hub connection
cleanly and exits 0, so its pod ends `Succeeded`, not `Failed`; it is gone within
15 s, inside the pod's 30 s grace period. Agents running on it end with the pod:
nothing is drained or moved, and their terminals read `unknown` on the server,
never completed. Start agents again after a runner rollout, or roll the runners
when none is busy. The runners need no `preStop` hook: no Service selects them,
since they dial out to the hub, so there are no endpoints to drain (see the
comment in `base/runners.yaml`).

## Supported scope

This is the first remote-execution slice of #745. What is outside it is refused
explicitly rather than misrouted:

- **Providers:** `claude_code` and `mock_cli`. Others read or write the
  server's own filesystem while they launch and are refused under the remote
  backend (see the reference).
- **Refused operations:** interactive attach from the server host (`cao
  launch` attach, the browser terminal), git worktrees, relative working
  directories, and Python workflow scripts and flow pre-scripts, which would
  run on the server's host.
- **One server:** its state lives on one RWO claim. Live agent processes do not
  survive the loss of their runner pod.
