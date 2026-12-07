#!/usr/bin/env bash
# Build and push the CAO image, then apply the EKS Auto Mode overlay: one
# cao-server and a pool of runners, wss:// between them, Bedrock through Pod
# Identity. Run after iac/cfn-auto-mode.yaml.
#
# Usage: examples/cao-clusters/kubernetes/remote-runners/overlays/eks/deploy.sh <stack-name>
#
# Requires aws, git, kubectl, openssl, python3 and sha256sum, with credentials
# for the stack's account and region (AWS_REGION) and cluster admin on the
# cluster (the stack grants it to whoever deployed it). docker is needed only
# when the image has to be built, that is when the stack's ECR repository has
# no image with the tag yet; a re-run with an already-pushed tag needs none.
#
# Optional:
#   CAO_BEDROCK_MODEL  model or inference profile for claude_code (default
#                      global.anthropic.claude-sonnet-4-6, the global
#                      cross-Region profile, which any region that has it
#                      serves and which may route requests to any commercial
#                      region; set a geographic profile such as
#                      us.anthropic.claude-sonnet-4-6 to keep requests in one
#                      geography)
#   CAO_EKS_SANDBOX    1 to run every runner in its own Nitro Sandbox
#                      (runtimeClassName isolated-sandbox, ../eks-sandbox);
#                      0 or unset for ordinary pods. Needs Kubernetes 1.36 or
#                      later and the aws-efs-csi-driver add-on 3.5.0 or later,
#                      both checked on the live cluster, and the stack's
#                      WorkspaceMountTargetIpA/B outputs. cao-server stays an
#                      ordinary pod either way, but it follows CAO_ARCH, whose
#                      sandbox default is arm64: cao-server moves to an arm64
#                      image on the cao-arm64 pool too, and the build needs a
#                      daemon that can build arm64.
#   CAO_RUNNER_MEMORY  the runner's memory, in whole Mi or Gi (default 2Gi).
#                      On plain EKS it is the limit over a 1Gi request, so at
#                      least 1Gi. With CAO_EKS_SANDBOX=1 it is the request and
#                      the limit: the VM is sized from the request, so this is
#                      all the memory the guest has, and the RuntimeClass adds
#                      256Mi on top for the sandbox itself.
#   CAO_ARCH           amd64 or arm64: the image's platform and the nodes both
#                      workloads run on (default arm64 with CAO_EKS_SANDBOX=1,
#                      amd64 otherwise). arm64 applies nodepool-arm64.yaml,
#                      since Auto Mode's general-purpose pool is amd64 only.
#   CAO_IMAGE_TAG      tag to push, used as given (default: the checkout's
#                      short commit id, a digest of the files the image is
#                      built from, and CAO_ARCH). With CAO_EKS_SANDBOX=1 a set
#                      CAO_IMAGE_TAG needs CAO_ARCH set too, matching the
#                      image: its platform is not checked.
#   CAO_IMAGE_REBUILD  1 to build and push a new image even if the content has
#                      not changed, with no cached layers, so it takes the OS
#                      package fixes published since the last build (the
#                      default tag names only this checkout's files, so a
#                      re-run reuses the pushed image). A later run without
#                      it keeps the rebuilt image cao-server runs, as long as
#                      the files are the same; set CAO_IMAGE_TAG to go back to
#                      another pushed image.
#
# The image is built by whatever daemon docker talks to. To build arm64 on an
# arm64 host, set DOCKER_HOST=ssh://<user>@<host>: the build, login and push
# all go to that daemon. The selected docker context (DOCKER_CONTEXT or the
# current one) is followed by exporting its endpoint as DOCKER_HOST (the login
# and push use a private DOCKER_CONFIG, which has no contexts); a tcp://
# context is refused. docker is needed only when the image is built; the image
# is ready before anything in the cluster changes.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: $0 <stack-name>" >&2
  exit 2
fi
STACK="$1"
: "${AWS_REGION:?set AWS_REGION to the region of the stack}"
NS=cao-remote
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/../../../../../.." && pwd)"
MODEL="${CAO_BEDROCK_MODEL:-global.anthropic.claude-sonnet-4-6}"

case "${CAO_IMAGE_REBUILD:-}" in
  ""|0|1) ;;
  *) echo "CAO_IMAGE_REBUILD must be 1, 0 or unset" >&2; exit 2 ;;
esac
case "${CAO_EKS_SANDBOX:-}" in
  ""|0|1) ;;
  *) echo "CAO_EKS_SANDBOX must be 1, 0 or unset" >&2; exit 2 ;;
esac
RUNNER_MEMORY="${CAO_RUNNER_MEMORY:-2Gi}"
if ! [[ "${RUNNER_MEMORY}" =~ ^([1-9][0-9]*)(Mi|Gi)$ ]]; then
  echo "CAO_RUNNER_MEMORY must be a whole number of Mi or Gi, such as 2Gi or 1536Mi" >&2
  exit 2
fi
# On plain EKS it is the limit over a fixed 1Gi request (../eks), and a limit
# below the request is invalid.
if [ "${CAO_EKS_SANDBOX:-}" != 1 ]; then
  mib="${BASH_REMATCH[1]}"
  if [ "${BASH_REMATCH[2]}" = Gi ]; then mib=$(( mib * 1024 )); fi
  if (( mib < 1024 )); then
    echo "CAO_RUNNER_MEMORY is the runner's memory limit on plain EKS and must be at least" >&2
    echo "its 1Gi request, such as 1Gi, 1536Mi or 3Gi" >&2
    exit 2
  fi
fi
# Graviton by default in a sandbox: one thread per core, so a sandbox's vCPUs
# are whole cores (on two-thread instances, core scheduling halves them).
if [ "${CAO_EKS_SANDBOX:-}" = 1 ]; then
  OVERLAY="$(cd "${HERE}/../eks-sandbox" && pwd)"
  ARCH="${CAO_ARCH:-arm64}"
else
  OVERLAY="${HERE}"
  ARCH="${CAO_ARCH:-amd64}"
fi
case "${ARCH}" in
  amd64|arm64) ;;
  *) echo "CAO_ARCH must be amd64 or arm64" >&2; exit 2 ;;
esac
# A pinned tag is used as given and its platform is not read, so in a sandbox,
# where the default is arm64, the architecture must be named with it. Images
# pushed before tags named an architecture are amd64.
if [ "${CAO_EKS_SANDBOX:-}" = 1 ] && [ -n "${CAO_IMAGE_TAG:-}" ] && [ -z "${CAO_ARCH:-}" ]; then
  echo "refusing CAO_IMAGE_TAG=${CAO_IMAGE_TAG} with CAO_EKS_SANDBOX=1 and no CAO_ARCH:" >&2
  echo "a sandbox defaults to arm64, and images pushed before tags named an architecture" >&2
  echo "are amd64. Set CAO_ARCH=amd64 or CAO_ARCH=arm64 to match the pinned image." >&2
  exit 2
fi

output() {
  local value
  value="$(aws cloudformation describe-stacks --stack-name "${STACK}" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text)"
  [ -n "${value}" ] && [ "${value}" != "None" ] || { echo "stack ${STACK} has no output $1" >&2; exit 1; }
  printf '%s' "${value}"
}

CLUSTER="$(output ClusterName)"
REPO_URI="$(output ServerRepositoryUri)"
VOLUME_HANDLE="$(output WorkspaceVolumeHandle)"
DNS_IP="$(output ClusterDnsIp)"
# The workspace's mount targets, for the sandboxed runners' NFS egress rule.
if [ "${CAO_EKS_SANDBOX:-}" = 1 ]; then
  MOUNT_IP_A="$(output WorkspaceMountTargetIpA)"
  MOUNT_IP_B="$(output WorkspaceMountTargetIpB)"
  ipv4='^(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])(\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])){3}$'
  for ip in "${MOUNT_IP_A}" "${MOUNT_IP_B}"; do
    [[ "${ip}" =~ ${ipv4} ]] \
      || { echo "stack ${STACK}'s mount target address ${ip} is not an IPv4 address" >&2; exit 1; }
  done
fi

if [ -n "${CAO_IMAGE_TAG:-}" ]; then
  TAG="${CAO_IMAGE_TAG}"
else
  # Immutable tags: the tag names the content the image is built from, so the
  # same files always give the same tag and any change, committed or not,
  # gives a new one. The OS packages the build upgrades are not part of it.
  # The image is single-architecture, so the tag names that too.
  TAG="$(git -C "${REPO}" rev-parse --short HEAD)-$(python3 "${HERE}/context-digest.py" "${REPO}")-${ARCH}"
fi
if [ "${CAO_IMAGE_REBUILD:-}" = 1 ]; then
  TAG="${TAG}-r$(date -u +%Y%m%d%H%M%S)"
fi

# Private scratch space (mode 0700): kubeconfig, the registry login, the token
# and TLS material while they are created. Removed on any exit.
umask 077
# The cluster's API endpoint must not be open to the internet (IAM still guards
# it, but this example never intends that). Checked on the live cluster, since
# the stack's rule is not evaluated for every way a stack can be updated.
OPEN="$(aws eks describe-cluster --name "${CLUSTER}" \
  --query "contains(cluster.resourcesVpcConfig.publicAccessCidrs, '0.0.0.0/0')" --output text)" \
  || { echo "could not read cluster ${CLUSTER}'s API endpoint settings" >&2; exit 1; }
if [ "${OPEN}" != "False" ]; then
  echo "refusing: cluster ${CLUSTER}'s API endpoint allows 0.0.0.0/0." >&2
  echo "Set PublicAccessCidrs on the stack to your own source ranges." >&2
  exit 1
fi

# Nitro Sandboxes need Kubernetes 1.36 or later, and EFS inside a sandbox the
# aws-efs-csi-driver add-on 3.5.0 or later. On an older cluster sandbox pods
# would stay Pending, so refuse before anything is built or applied.
if [ "${CAO_EKS_SANDBOX:-}" = 1 ]; then
  version="$(aws eks describe-cluster --name "${CLUSTER}" --query cluster.version --output text)" \
    || { echo "could not read cluster ${CLUSTER}'s Kubernetes version" >&2; exit 1; }
  if ! [[ "${version}" =~ ^([0-9]+)\.([0-9]+)$ ]] \
    || (( BASH_REMATCH[1] < 1 || (BASH_REMATCH[1] == 1 && BASH_REMATCH[2] < 36) )); then
    echo "refusing CAO_EKS_SANDBOX=1: cluster ${CLUSTER} runs Kubernetes ${version}," >&2
    echo "and Nitro Sandboxes need 1.36 or later. Upgrade the cluster first (README)." >&2
    exit 1
  fi
  efs="$(aws eks describe-addon --cluster-name "${CLUSTER}" --addon-name aws-efs-csi-driver \
    --query addon.addonVersion --output text)" \
    || { echo "could not read cluster ${CLUSTER}'s aws-efs-csi-driver add-on version" >&2; exit 1; }
  if ! [[ "${efs}" =~ ^v([0-9]+)\.([0-9]+)\.[0-9]+(-|$) ]] \
    || (( BASH_REMATCH[1] < 3 || (BASH_REMATCH[1] == 3 && BASH_REMATCH[2] < 5) )); then
    echo "refusing CAO_EKS_SANDBOX=1: cluster ${CLUSTER}'s aws-efs-csi-driver add-on is ${efs}," >&2
    echo "and EFS in a Nitro Sandbox needs 3.5.0 or later. Update the add-on first." >&2
    exit 1
  fi
fi

CTX="$(mktemp -d)"
trap 'rm -rf "${CTX}"' EXIT
export KUBECONFIG="${CTX}/kubeconfig"
aws eks update-kubeconfig --name "${CLUSTER}" --kubeconfig "${KUBECONFIG}" >/dev/null
k() { kubectl "$@"; }

# A plain run (no CAO_IMAGE_TAG, no rebuild) after a CAO_IMAGE_REBUILD=1 run
# keeps the rebuilt image of the same content that cao-server runs, rather
# than going back to the content tag, which is still in the repository, and
# rolling the pods back to the packages from before the rebuild. A content
# change gives a new content tag, and with it a new build.
if [ -z "${CAO_IMAGE_TAG:-}" ] && [ "${CAO_IMAGE_REBUILD:-}" != 1 ]; then
  live_image="$(k -n "${NS}" get statefulset cao-server --ignore-not-found \
    -o 'jsonpath={.spec.template.spec.containers[?(@.name=="cao-server")].image}')"
  if [[ "${live_image}" =~ ^"${REPO_URI}:${TAG}"-r[0-9]{14}$ ]]; then
    TAG="${live_image##*:}"
    echo "keeping the rebuilt image ${live_image}"
  fi
fi

# 1. The image, before any change to the cluster, so a failed lookup, build
#    or push leaves the cluster as it was. Pushed once per tag (the
#    repository's tags are immutable). The registry login goes to a docker
#    config under CTX, so the user's own config is never written and the
#    token goes with CTX on any exit.
REGISTRY="${REPO_URI%%/*}"
if lookup="$(aws ecr describe-images --repository-name "${REPO_URI#*/}" \
  --image-ids "imageTag=${TAG}" 2>&1 >/dev/null)"; then
  echo "image ${REPO_URI}:${TAG} already pushed"
elif ! grep -q ImageNotFoundException <<<"${lookup}"; then
  echo "could not look up image ${REPO_URI}:${TAG}: ${lookup}" >&2
  exit 1
else
  # A rebuild must not reuse cached layers, or the apk upgrade layer, and with
  # it the old packages, would be kept.
  fresh=()
  if [ "${CAO_IMAGE_REBUILD:-}" = 1 ]; then fresh=(--pull --no-cache); fi
  # The registry login and push below use a private DOCKER_CONFIG, which has
  # none of the user's docker contexts, while the build uses the user's own
  # config. Left to themselves the two could pick different daemons: the build
  # the user's current context, the push the private config's default. So the
  # selected context (DOCKER_CONTEXT, or the current one, `default` included) is
  # always resolved, here, to an explicit endpoint, which is exported as
  # DOCKER_HOST for all three; DOCKER_CONTEXT is then unset, so nothing can pick
  # another daemon from it. An explicit DOCKER_HOST is kept as given (docker
  # itself prefers it to DOCKER_CONTEXT). A tcp:// endpoint may need the
  # context's TLS settings, which DOCKER_HOST does not carry: refused, before
  # anything is built or applied. Only here, where an image is built: a run
  # whose image is already pushed needs no docker at all. `docker context
  # inspect` with no name reads the selected context (Docker CLI 19.03 and
  # later; `docker context show` needs 23.0). The endpoint is a URL with no
  # space in it, so the line splits at its last space.
  if [ -z "${DOCKER_HOST:-}" ]; then
    selected="$(docker context inspect --format '{{.Name}} {{.Endpoints.docker.Host}}')"
    context="${selected% *}"
    endpoint="${selected##* }"
    case "${endpoint}" in
      unix://*|npipe://*|ssh://*) export DOCKER_HOST="${endpoint}" ;;
      *)
        echo "refusing: the docker context ${context} uses ${endpoint:-no endpoint}, which may need" >&2
        echo "the context's TLS settings; the registry login and push cannot use them." >&2
        echo "Set DOCKER_HOST (and DOCKER_TLS_VERIFY, DOCKER_CERT_PATH) instead." >&2
        exit 1 ;;
    esac
  fi
  unset DOCKER_CONTEXT
  docker build -q --platform "linux/${ARCH}" ${fresh[@]+"${fresh[@]}"} \
    -f "${REPO}/examples/cao-clusters/kubernetes/eks/Dockerfile" -t "${REPO_URI}:${TAG}" "${REPO}"
  mkdir "${CTX}/docker"
  aws ecr get-login-password \
    | DOCKER_CONFIG="${CTX}/docker" docker login --username AWS --password-stdin "${REGISTRY}" >/dev/null
  DOCKER_CONFIG="${CTX}/docker" docker push -q "${REPO_URI}:${TAG}"
fi

# 2. NetworkPolicy enforcement. In Auto Mode it is off until this ConfigMap
#    exists, and NetworkPolicy objects are accepted and ignored meanwhile. It
#    goes first, before any CAO object.
k apply -f - <<'YAML'
apiVersion: v1
kind: ConfigMap
metadata:
  name: amazon-vpc-cni
  namespace: kube-system
data:
  enable-network-policy-controller: "true"
YAML

# Auto Mode's general-purpose pool launches amd64 nodes only.
if [ "${ARCH}" = arm64 ]; then
  k apply -f "${HERE}/nodepool-arm64.yaml"
fi

k apply -f "${HERE}/../../base/namespace.yaml"

# 3. The runner token, minted once and kept: a new one would lock out runners
#    already connected.
#    Written to a private file, never passed on a command line.
if ! k -n "${NS}" get secret cao-runner-token >/dev/null 2>&1; then
  token="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
  [ "${#token}" -eq 48 ] || { echo "could not generate a runner token" >&2; exit 1; }
  printf '%s' "${token}" > "${CTX}/token"
  unset token
  k -n "${NS}" create secret generic cao-runner-token --from-file=token="${CTX}/token"
  rm -f "${CTX}/token"
fi

# 4. TLS for the hub: a CA made for this purpose signs the hub's certificate.
#    The certificate and key go to the cao-hub-tls Secret (server only), the
#    CA certificate to the cao-hub-ca ConfigMap (runners). The CA key is used
#    once and discarded. What is in the cluster is checked on every run: if
#    either object is missing, the certificate does not verify against the CA
#    under strict X.509 rules for a TLS server named cao-server.<ns>.svc (as
#    Python 3.13+ clients verify by default; material from before the CA had
#    keyUsage fails this), or it expires within 30 days, both are issued
#    anew. Delete cao-hub-tls to rotate. A hash of both goes into the server
#    and runner pod templates (step 6), so new material rolls them, also on a
#    run after one that failed.
live() {  # live <kind> <name> <jsonpath key>: the value, empty if absent
  k -n "${NS}" get "$1" "$2" --ignore-not-found -o "jsonpath={.data.${3//./\\.}}"
}
tls_b64="$(live secret cao-hub-tls tls.crt)"
ca_pem="$(live configmap cao-hub-ca ca.crt)"
printf '%s' "${tls_b64}" | base64 -d > "${CTX}/tls.crt"
printf '%s\n' "${ca_pem}" > "${CTX}/ca.crt"
tls_holds() {  # the certificate verifies strictly against the CA, 30+ days left
  openssl verify -x509_strict -purpose sslserver -verify_hostname "cao-server.${NS}.svc" \
    -CAfile "${CTX}/ca.crt" "${CTX}/tls.crt" >/dev/null 2>&1 \
    && openssl x509 -checkend 2592000 -noout -in "${CTX}/tls.crt" >/dev/null 2>&1
}
if [ -z "${tls_b64}" ] || [ -z "${ca_pem}" ] || ! tls_holds; then
  (
    cd "${CTX}"
    # Every extension spelled out, in a config of its own, not left to the
    # openssl version's defaults or to the ambient OPENSSL_CONF (with an
    # empty one, req adds no basicConstraints to the CA).
    cat > ca.cnf <<'CNF'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no
[dn]
CN = cao-remote hub CA
[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
CNF
    openssl req -config ca.cnf -x509 -new -nodes -newkey rsa:3072 -sha256 -days 365 \
      -keyout ca.key -out ca.crt 2>/dev/null
    printf '[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = cao-server.%s.svc\n' \
      "${NS}" > csr.cnf
    openssl req -config csr.cnf -new -nodes -newkey rsa:3072 -sha256 \
      -keyout tls.key -out tls.csr 2>/dev/null
    {
      printf 'subjectAltName=DNS:cao-server.%s.svc,DNS:cao-server.%s,DNS:cao-server\n' "${NS}" "${NS}"
      printf 'basicConstraints=critical,CA:FALSE\n'
      printf 'keyUsage=critical,digitalSignature,keyEncipherment\n'
      printf 'extendedKeyUsage=serverAuth\n'
      printf 'subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n'
    } > ext.cnf
    openssl x509 -req -in tls.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 365 -sha256 \
      -extfile ext.cnf -out tls.crt 2>/dev/null
    rm -f ca.key ca.srl tls.csr ext.cnf ca.cnf csr.cnf
  )
  # What was just issued must pass the same check, or every later run would
  # issue again and the runners might reject the hub: stop before applying.
  if ! tls_holds; then
    echo "the newly issued hub TLS material does not pass strict verification" >&2
    openssl verify -x509_strict -purpose sslserver -verify_hostname "cao-server.${NS}.svc" \
      -CAfile "${CTX}/ca.crt" "${CTX}/tls.crt" >&2 || true
    exit 1
  fi
  k -n "${NS}" create secret tls cao-hub-tls --cert="${CTX}/tls.crt" --key="${CTX}/tls.key" \
    --dry-run=client -o yaml | k apply -f -
  k -n "${NS}" create configmap cao-hub-ca --from-file=ca.crt="${CTX}/ca.crt" \
    --dry-run=client -o yaml | k apply -f -
  rm -f "${CTX}/tls.key"
fi
TLS_HASH="$(cat "${CTX}/tls.crt" "${CTX}/ca.crt" | sha256sum | cut -c1-16)"

# 5. Provider settings for the runners. No credentials: Pod Identity supplies
#    them. Their hash goes into the runner pod template (step 6), so a change
#    rolls the runners; running panes keep the environment they started with.
k -n "${NS}" create configmap cao-provider-env \
  --from-literal=CLAUDE_CODE_USE_BEDROCK=1 \
  --from-literal="AWS_REGION=${AWS_REGION}" \
  --from-literal="ANTHROPIC_MODEL=${MODEL}" \
  --dry-run=client -o yaml > "${CTX}/provider-env.yaml"
k apply -f "${CTX}/provider-env.yaml"
PROVIDER_HASH="$(sha256sum "${CTX}/provider-env.yaml" | cut -c1-16)"

# 6. The overlay (../eks-sandbox with CAO_EKS_SANDBOX=1), with the stack's
#    values, the architecture and the runner memory rendered in.
k kustomize "${OVERLAY}" \
  | sed -e "s|<server-repository-uri>:<image-tag>|${REPO_URI}:${TAG}|" \
        -e "s|<workspace-volume-handle>|${VOLUME_HANDLE}|" \
        -e "s|<cluster-dns-ip>|${DNS_IP}|" \
        -e "s|<provider-env-hash>|${PROVIDER_HASH}|" \
        -e "s|<hub-tls-hash>|${TLS_HASH}|" \
        -e "s|<node-arch>|${ARCH}|g" \
        -e "s|<runner-memory>|${RUNNER_MEMORY}|g" \
        -e "s|<efs-mount-target-ip-a>|${MOUNT_IP_A:-}|" \
        -e "s|<efs-mount-target-ip-b>|${MOUNT_IP_B:-}|" \
  > "${CTX}/rendered.yaml"
if grep -n '<[a-z-]*>' "${CTX}/rendered.yaml"; then
  echo "unrendered placeholder in the overlay" >&2
  exit 1
fi
k apply -f "${CTX}/rendered.yaml"

k -n "${NS}" rollout status statefulset/cao-server --timeout=600s
k -n "${NS}" rollout status deployment/cao-runner --timeout=600s
k -n "${NS}" exec cao-server-0 -- curl -fsS localhost:9889/runners
echo
