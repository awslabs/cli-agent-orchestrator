"""The remote-runner Kubernetes example keeps the #745 deployment rules.

These read the manifests, so an edit cannot quietly expose the hub, mount an
API token into runner pods, or turn on cleartext outside the local overlay.
The EKS overlay's CloudFormation template (``overlays/eks/iac``) is checked
here too.

Two groups of tests need tools on ``PATH`` and are skipped, not failed,
without them, so a green run without the tools covers less than half of this
module (``pytest -rs`` lists the skips):

- ``kubectl``: the rendered-overlay tests (``needs_kubectl``) render the base
  and the overlays with ``kubectl kustomize``;
- ``kubectl`` and a working ``openssl``: every test that takes the
  ``deploy`` fixture runs the real ``overlays/eks/deploy.sh`` against the stub
  ``aws``, ``kubectl`` and ``docker`` in ``fixtures/eks_deploy_stubs`` (the
  stub ``kubectl`` runs the real one for ``kustomize`` and client-side
  ``--dry-run``; ``openssl`` issues and checks the hub's TLS material). Nothing
  reaches AWS or a cluster.
"""

import base64
import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples/cao-clusters/kubernetes/remote-runners"
BASE = EXAMPLE / "base"
KIND = EXAMPLE / "overlays/kind"
EKS = EXAMPLE / "overlays/eks"
EKS_SANDBOX = EXAMPLE / "overlays/eks-sandbox"
HUB_PORT = 9891
API_PORT = 9889


def _docs(paths) -> List[Dict]:
    out = []
    for path in paths:
        out.extend(d for d in yaml.safe_load_all(path.read_text()) if d)
    return out


def _manifest_paths() -> List[Path]:
    """Every Kubernetes manifest; ``iac/`` holds CloudFormation, not manifests."""
    return sorted(p for p in EXAMPLE.rglob("*.yaml") if "iac" not in p.relative_to(EXAMPLE).parts)


def _base() -> List[Dict]:
    return _docs(sorted(BASE.glob("*.yaml")))


def _workloads(docs) -> List[Dict]:
    return [d for d in docs if d["kind"] in ("Deployment", "StatefulSet")]


def _one(docs, kind, name) -> Dict:
    found = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"{kind}/{name}: {len(found)}"
    return found[0]


def _container(workload, name) -> Dict:
    return next(c for c in workload["spec"]["template"]["spec"]["containers"] if c["name"] == name)


def _env(container) -> Dict[str, Dict]:
    return {e["name"]: e for e in container.get("env", [])}


def _runner(docs) -> Dict:
    return _one(docs, "Deployment", "cao-runner")


def _server(docs) -> Dict:
    return _one(docs, "StatefulSet", "cao-server")


# --- the hub port stays in the cluster ------------------------------------------


def test_nothing_in_the_example_exposes_a_port_outside_the_cluster():
    docs = _docs(_manifest_paths())
    assert not [d for d in docs if d.get("kind") in ("Ingress", "Gateway", "HTTPRoute")]
    services = [d for d in docs if d.get("kind") == "Service"]
    assert services, "the example has no Service"
    for service in services:
        assert service["spec"].get("type") == "ClusterIP", service["metadata"]["name"]
        assert not service["spec"].get("externalIPs"), service["metadata"]["name"]
        assert not any("nodePort" in p for p in service["spec"]["ports"])


def test_only_runner_pods_reach_the_hub():
    docs = _base()
    policies = {d["metadata"]["name"]: d for d in docs if d["kind"] == "NetworkPolicy"}
    deny = policies["default-deny"]["spec"]
    assert deny["podSelector"] == {} and set(deny["policyTypes"]) == {"Ingress", "Egress"}
    to_server = [
        p
        for p in policies.values()
        if p["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/name")
        == "cao-server"
        and "Ingress" in p["spec"]["policyTypes"]
    ]
    assert len(to_server) == 1
    rules = to_server[0]["spec"]["ingress"]
    assert len(rules) == 1, "runners must be admitted by exactly one rule"
    for rule in rules:
        assert rule["from"] == [
            {"podSelector": {"matchLabels": {"app.kubernetes.io/component": "runner"}}}
        ]
        assert {p["port"] for p in rule["ports"]} == {HUB_PORT, API_PORT}
    labels = _runner(docs)["spec"]["template"]["metadata"]["labels"]
    assert labels["app.kubernetes.io/component"] == "runner"
    assert (
        _server(docs)["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component")
        != "runner"
    )


def test_runners_and_the_server_keep_the_paths_they_need():
    """Under default-deny, a missing egress rule leaves the deployment unusable."""
    docs = _base()
    policies = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    # Exactly these policies, so no extra one can widen what default-deny closed.
    assert set(policies) == {"default-deny", "cao-server-ingress", "allow-dns", "runner-egress"}
    assert "egress" not in policies["default-deny"] and "ingress" not in policies["default-deny"]
    assert policies["cao-server-ingress"]["policyTypes"] == ["Ingress"]
    assert policies["allow-dns"]["policyTypes"] == ["Egress"]
    egress = policies["runner-egress"]
    assert len(egress["egress"]) == 2, "runner egress is the hub/API rule and the public 443 rule"
    assert egress["podSelector"] == {"matchLabels": {"app.kubernetes.io/component": "runner"}}
    assert egress["policyTypes"] == ["Egress"]
    to_server = [
        r
        for r in egress["egress"]
        if r["to"] == [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "cao-server"}}}]
    ]
    assert len(to_server) == 1
    assert {p["port"] for p in to_server[0]["ports"]} == {HUB_PORT, API_PORT}
    public = [r for r in egress["egress"] if "ipBlock" in r["to"][0]]
    assert len(public) == 1 and public[0]["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0"
    assert [p["port"] for p in public[0]["ports"]] == [443]
    # Public addresses only: never the cluster's own (private and carrier-grade
    # NAT ranges, which some clusters give pods) or the metadata service.
    assert sorted(public[0]["to"][0]["ipBlock"]["except"]) == sorted(
        ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"]
    )
    dns = policies["allow-dns"]
    assert dns["podSelector"] == {"matchLabels": {"app.kubernetes.io/part-of": "cao-remote"}}
    (rule,) = dns["egress"]
    assert rule["to"] == [
        {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
        }
    ]
    assert {(p["port"], p["protocol"]) for p in rule["ports"]} == {(53, "UDP"), (53, "TCP")}
    for workload in _workloads(docs):
        labels = workload["spec"]["template"]["metadata"]["labels"]
        assert labels["app.kubernetes.io/part-of"] == "cao-remote", workload["metadata"]["name"]


def test_every_container_drops_privileges():
    """No container can gain privileges or keeps a Linux capability."""
    containers = [
        c for w in _workloads(_base()) for c in w["spec"]["template"]["spec"]["containers"]
    ]
    assert containers
    for container in containers:
        context = container.get("securityContext") or {}
        assert context.get("allowPrivilegeEscalation") is False, container["name"]
        assert context.get("capabilities", {}).get("drop") == ["ALL"], container["name"]


def test_service_names_do_not_assume_a_cluster_dns_domain():
    for path in EXAMPLE.rglob("*"):
        if path.is_file() and path.suffix in (".yaml", ".sh"):
            code = [ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("#")]
            assert not [ln for ln in code if "cluster.local" in ln], path
    env = _env(_container(_runner(_base()), "runner"))
    assert env["CAO_RUNNER_SERVER_URL"]["value"] == f"ws://cao-server.cao-remote.svc:{HUB_PORT}"


# --- one pool of identical runners ------------------------------------------------


def test_one_pool_of_identical_runners_one_per_node():
    docs = _base()
    runners = [
        w
        for w in _workloads(docs)
        if w["spec"]["template"]["metadata"]["labels"].get("app.kubernetes.io/component")
        == "runner"
    ]
    assert [w["metadata"]["name"] for w in runners] == ["cao-runner"]
    spec = runners[0]["spec"]["template"]["spec"]
    (term,) = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert term["topologyKey"] == "kubernetes.io/hostname"
    assert term["labelSelector"]["matchLabels"] == {"app.kubernetes.io/name": "cao-runner"}
    # A surge pod could not schedule beside a runner on every node.
    assert runners[0]["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
    }
    env = _env(_container(runners[0], "runner"))
    assert env["CAO_RUNNER_MAX_TERMINALS"]["value"] == "1"
    assert "CAO_RUNNER_CLAIMS" not in env
    assert "CAO_RUNNER_RESERVED_SESSIONS" not in _env(_container(_server(docs), "cao-server"))


def test_the_example_has_no_supervisor_role():
    for path in EXAMPLE.rglob("*"):
        if path.is_file():
            assert "supervisor" not in path.read_text().lower(), path


def test_the_server_is_one_replica_with_its_own_claim():
    server = _server(_base())
    assert server["spec"]["replicas"] == 1
    (claim,) = server["spec"]["volumeClaimTemplates"]
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    env = _env(_container(server, "cao-server"))
    assert env["CAO_TERMINAL_BACKEND"]["value"] == "remote"


def test_runner_pods_reap_orphans_and_need_no_kubernetes_api():
    for workload in _workloads(_base()):
        spec = workload["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False, workload["metadata"]["name"]
    assert _runner(_base())["spec"]["template"]["spec"]["shareProcessNamespace"] is True


# --- credentials ---------------------------------------------------------------------


def test_the_runner_token_is_a_mounted_file_never_an_env_value():
    for workload in _workloads(_base()):
        spec = workload["spec"]["template"]["spec"]
        (container,) = spec["containers"]
        env = _env(container)
        assert "CAO_RUNNER_TOKEN" not in env
        assert env["CAO_RUNNER_TOKEN_FILE"]["value"] == "/var/run/cao-runner/token"
        mount = next(m for m in container["volumeMounts"] if m["name"] == "runner-token")
        assert mount["mountPath"] == "/var/run/cao-runner" and mount["readOnly"] is True
        volume = next(v for v in spec["volumes"] if v["name"] == "runner-token")
        assert volume["secret"]["secretName"] == "cao-runner-token"


def test_no_api_credential_anywhere_in_the_example():
    """With terminal.backend=remote the server refuses to start with API auth on."""
    for path in EXAMPLE.rglob("*"):
        if path.is_file() and path.suffix in (".yaml", ".sh"):
            text = path.read_text()
            assert "CAO_AUTH" not in text, path
    for workload in _workloads(_base()):
        (container,) = workload["spec"]["template"]["spec"]["containers"]
        refs = [e for e in container.get("envFrom", [])]
        names = {(r.get("secretRef") or r.get("configMapRef"))["name"] for r in refs}
        assert names <= {"cao-provider-env", "cao-provider-credentials"}


def test_provider_credentials_reach_only_runner_pods():
    docs = _base()
    assert "envFrom" not in _container(_server(docs), "cao-server")
    refs = _container(_runner(docs), "runner")["envFrom"]
    assert all((r.get("secretRef") or r.get("configMapRef"))["optional"] is True for r in refs)


# --- transport -----------------------------------------------------------------------


def test_cleartext_is_opted_into_only_by_the_kind_overlay():
    env = _env(_container(_runner(_base()), "runner"))
    # Explicit, so an envFrom source (cao-provider-env) cannot override it.
    assert env["CAO_RUNNER_ALLOW_INSECURE"] == {"name": "CAO_RUNNER_ALLOW_INSECURE", "value": "0"}
    for workload in _workloads(_base()):
        for container in workload["spec"]["template"]["spec"]["containers"]:
            assert _env(container).get("CAO_RUNNER_ALLOW_INSECURE", {}).get("value") in (
                None,
                "0",
            )
    holders = sorted(
        p.relative_to(EXAMPLE).as_posix()
        for p in _manifest_paths()
        if any(
            "CAO_RUNNER_ALLOW_INSECURE" in line and '"1"' in line
            for line in p.read_text().splitlines()
            if not line.lstrip().startswith("#")
        )
    )
    assert holders == ["overlays/kind/kustomization.yaml"]


def test_the_base_names_no_storage_class_registry_or_provider():
    docs = _base()
    claim = _one(docs, "PersistentVolumeClaim", "cao-remote-workspace")
    assert claim["spec"]["accessModes"] == ["ReadWriteMany"]
    assert "storageClassName" not in claim["spec"]
    for workload in _workloads(docs):
        for container in workload["spec"]["template"]["spec"]["containers"]:
            assert container["image"] == "cao-server"
            env = _env(container)
            assert not [n for n in env if n.startswith(("AWS_", "ANTHROPIC_", "CLAUDE_"))]


def test_the_kind_deploy_script_is_valid_and_mints_a_non_empty_token():
    script = KIND / "deploy.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text()
    assert "secrets.token_hex" in text and '"${#token}" -eq 48' in text
    assert "CAO_AUTH" not in text


# --- rendered, where kubectl is available --------------------------------------------


def _render(path) -> List[Dict]:
    out = subprocess.run(
        ["kubectl", "kustomize", str(path)], check=True, capture_output=True, text=True
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


needs_kubectl = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl not installed")


@needs_kubectl
def test_the_rendered_base_is_secure_by_default():
    docs = _render(BASE)
    assert {d["metadata"].get("namespace") for d in docs if d["kind"] != "Namespace"} == {
        "cao-remote"
    }
    env = _env(_container(_runner(docs), "runner"))
    assert env["CAO_RUNNER_ALLOW_INSECURE"]["value"] == "0"
    assert env["CAO_RUNNER_SERVER_URL"]["value"].startswith("ws://")  # refused without opt-in


@needs_kubectl
def test_the_rendered_kind_overlay_binds_the_workspace_and_opts_into_cleartext():
    docs = _render(KIND)
    env = _env(_container(_runner(docs), "runner"))
    assert env["CAO_RUNNER_ALLOW_INSECURE"]["value"] == "1"
    claim = _one(docs, "PersistentVolumeClaim", "cao-remote-workspace")
    volume = _one(docs, "PersistentVolume", "cao-remote-workspace")
    assert (
        claim["spec"]["storageClassName"] == ""
        and claim["spec"]["volumeName"] == "cao-remote-workspace"
    )
    assert volume["spec"]["claimRef"] == {"namespace": "cao-remote", "name": "cao-remote-workspace"}
    assert "ReadWriteMany" in volume["spec"]["accessModes"]
    # The overlay changes nothing else about the runner.
    base_env = _env(_container(_runner(_render(BASE)), "runner"))
    assert set(env) == set(base_env)
    assert {n for n in env if env[n] != base_env[n]} == {"CAO_RUNNER_ALLOW_INSECURE"}


# --- the EKS Auto Mode overlay ------------------------------------------------------


class _CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation's short-form tags (``!Ref``, ``!Sub``, ...) as plain values."""


_CfnLoader.add_multi_constructor(
    "!",
    lambda loader, suffix, node: (
        loader.construct_scalar(node)
        if isinstance(node, yaml.ScalarNode)
        else (
            loader.construct_sequence(node)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_mapping(node)
        )
    ),
)


def _cfn() -> Dict:
    return yaml.load((EKS / "iac/cfn-auto-mode.yaml").read_text(), Loader=_CfnLoader)


def _resources(kind) -> Dict[str, Dict]:
    return {n: r for n, r in _cfn()["Resources"].items() if r["Type"] == kind}


def test_the_eks_cluster_api_is_reachable_only_from_listed_sources():
    template = _cfn()
    (cluster,) = _resources("AWS::EKS::Cluster").values()
    vpc = cluster["Properties"]["ResourcesVpcConfig"]
    assert vpc["PublicAccessCidrs"] == "PublicAccessCidrs"
    assert vpc["EndpointPrivateAccess"] is True
    # No default: the operator names the sources, and 0.0.0.0/0 is never implied.
    assert "Default" not in template["Parameters"]["PublicAccessCidrs"]
    assert cluster["Properties"]["AccessConfig"]["AuthenticationMode"] == "API"
    assert cluster["Properties"]["EncryptionConfig"][0]["Resources"] == ["secrets"]


def test_the_control_plane_log_group_is_in_the_stack_and_expires():
    """Otherwise EKS creates it outside the stack, and delete-stack leaves it, unexpiring."""
    template = _cfn()
    ((name, group),) = _resources("AWS::Logs::LogGroup").items()
    # The name EKS writes control-plane logs to.
    assert group["Properties"]["LogGroupName"] == "/aws/eks/${ClusterName}/cluster"
    assert group["Properties"]["RetentionInDays"] == 30
    assert group.get("DeletionPolicy", "Delete") == "Delete"
    ((cluster_name, cluster),) = _resources("AWS::EKS::Cluster").items()
    assert name in cluster["DependsOn"]  # created before EKS would create its own
    assert cluster["Properties"]["Logging"]["ClusterLogging"]["EnabledTypes"]
    assert template["Resources"][cluster_name]["Properties"]["Name"] == "ClusterName"


def test_the_eks_cluster_is_auto_mode_with_a_pinned_service_range():
    (cluster,) = _resources("AWS::EKS::Cluster").values()
    props = cluster["Properties"]
    assert props["ComputeConfig"]["Enabled"] is True
    assert props["StorageConfig"]["BlockStorage"]["Enabled"] is True
    assert props["KubernetesNetworkConfig"]["ElasticLoadBalancing"]["Enabled"] is True
    assert props["BootstrapSelfManagedAddons"] is False
    # deploy.sh renders the node-local DNS address from this range.
    assert props["KubernetesNetworkConfig"]["ServiceIpv4Cidr"] == "ServiceIpv4Cidr"


def test_only_the_runner_service_account_gets_bedrock_and_only_for_the_allowed_models():
    (association,) = _resources("AWS::EKS::PodIdentityAssociation").values()
    # Fixed, not parameters: the manifests name them.
    assert association["Properties"]["Namespace"] == "cao-remote"
    assert association["Properties"]["ServiceAccount"] == "cao-runner"
    assert _one(_docs([EKS / "serviceaccount.yaml"]), "ServiceAccount", "cao-runner")
    (policy,) = _resources("AWS::IAM::ManagedPolicy").values()
    statements = {s["Sid"]: s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements) == {"InvokeAllowedModels", "ReadModelCatalogue"}
    invoke = statements["InvokeAllowedModels"]
    assert invoke["Action"] == ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    assert invoke["Resource"] != "*"
    assert all(r.endswith("${BedrockModelPattern}") for r in invoke["Resource"])
    catalogue = statements["ReadModelCatalogue"]["Action"]
    assert all(a.startswith(("bedrock:List", "bedrock:Get")) for a in catalogue)
    # The only other Pod Identity roles are the EFS driver's, for EFS only.
    (addon,) = _resources("AWS::EKS::Addon").values()
    assert addon["Properties"]["AddonName"] == "aws-efs-csi-driver"
    roles = {
        a["ServiceAccount"]: _cfn()["Resources"][a["RoleArn"].split(".")[0]]
        for a in addon["Properties"]["PodIdentityAssociations"]
    }
    assert set(roles) == {"efs-csi-controller-sa", "efs-csi-node-sa"}
    controller = roles["efs-csi-controller-sa"]["Properties"]
    policies = [p.rsplit("/", 1)[-1] for p in controller["ManagedPolicyArns"]]
    assert policies == ["AmazonEFSCSIDriverPolicy"]
    node = roles["efs-csi-node-sa"]["Properties"]
    assert "ManagedPolicyArns" not in node
    node_role = next(
        a["RoleArn"]
        for a in addon["Properties"]["PodIdentityAssociations"]
        if a["ServiceAccount"] == "efs-csi-node-sa"
    ).split(".")[0]
    node_policies = [p["PolicyDocument"] for p in node.get("Policies", [])] + [
        r["Properties"]["PolicyDocument"]
        for r in _cfn()["Resources"].values()
        if r["Type"] in ("AWS::IAM::RolePolicy", "AWS::IAM::Policy")
        and node_role in (r["Properties"].get("RoleName"), *r["Properties"].get("Roles", []))
    ]
    assert node_policies
    actions = {
        a
        for doc in node_policies
        for st in doc["Statement"]
        for a in ([st["Action"]] if isinstance(st["Action"], str) else st["Action"])
    }
    assert all(a.startswith(("elasticfilesystem:", "ec2:Describe")) for a in actions)


def test_the_default_model_is_a_global_profile_the_runner_policy_allows():
    """A geographic profile (au., us., eu.) works only in its own regions."""
    import fnmatch

    text = (EKS / "deploy.sh").read_text()
    (model,) = re.findall(r'MODEL="\$\{CAO_BEDROCK_MODEL:-([^}]+)\}"', text)
    assert model.startswith("global.anthropic.")
    template = _cfn()
    pattern = template["Parameters"]["BedrockModelPattern"]["Default"]
    (policy,) = _resources("AWS::IAM::ManagedPolicy").values()
    (invoke,) = [
        s
        for s in policy["Properties"]["PolicyDocument"]["Statement"]
        if s["Sid"] == "InvokeAllowedModels"
    ]
    resources = [
        r.replace("${BedrockModelPattern}", pattern)
        .replace("${AWS::Partition}", "aws")
        .replace("${AWS::Region}", "ap-southeast-2")
        .replace("${AWS::AccountId}", "111122223333")
        for r in invoke["Resource"]
    ]
    allowed = lambda arn: any(fnmatch.fnmatchcase(arn, r) for r in resources)
    foundation = model.split(".", 1)[1]
    # The three ARNs Bedrock authorizes for a global profile (the Bedrock user
    # guide, "Global cross-Region inference", IAM policy requirements).
    for arn in (
        f"arn:aws:bedrock:ap-southeast-2:111122223333:inference-profile/{model}",
        f"arn:aws:bedrock:ap-southeast-2::foundation-model/{foundation}",
        f"arn:aws:bedrock:::foundation-model/{foundation}",
    ):
        assert allowed(arn), arn
    # Not another account's profile, nor other providers' models.
    assert not allowed(f"arn:aws:bedrock:ap-southeast-2:444455556666:inference-profile/{model}")
    assert not allowed("arn:aws:bedrock:::foundation-model/amazon.nova-pro-v1:0")


def test_the_stack_refuses_an_open_api_endpoint_and_names_that_do_not_fit():
    import re

    template = _cfn()
    (assertion,) = template["Rules"]["NoOpenApiEndpoint"]["Assertions"]
    assert "0.0.0.0/0" in str(assertion["Assert"])
    name = re.compile(template["Parameters"]["ClusterName"]["AllowedPattern"])
    assert name.fullmatch("cao-remote") and name.fullmatch("a" * 40)
    for bad in ("Cao-remote", "cao-remote-", "a" * 41):
        assert not name.fullmatch(bad), bad
    vpc = re.compile(template["Parameters"]["VpcCidr"]["AllowedPattern"])
    assert vpc.fullmatch("10.42.0.0/18") and not vpc.fullmatch("10.42.0.0/19")


def test_the_eks_workspace_and_registry_are_private():
    (group,) = _resources("AWS::EC2::SecurityGroup").values()
    (rule,) = group["Properties"]["SecurityGroupIngress"]
    assert (rule["IpProtocol"], rule["FromPort"], rule["ToPort"]) == ("tcp", 2049, 2049)
    assert "CidrIp" not in rule and rule["SourceSecurityGroupId"]
    (filesystem,) = _resources("AWS::EFS::FileSystem").values()
    assert filesystem["Properties"]["Encrypted"] is True
    (repository,) = _resources("AWS::ECR::Repository").values()
    props = repository["Properties"]
    assert props["ImageTagMutability"] == "IMMUTABLE"
    assert props["ImageScanningConfiguration"] == {"ScanOnPush": True}
    assert "RepositoryPolicyText" not in props


_EFS_CLIENT = {
    "elasticfilesystem:ClientMount",
    "elasticfilesystem:ClientWrite",
    "elasticfilesystem:ClientRootAccess",
}


def _as_set(value):
    return {value} if isinstance(value, str) else set(value)


# The condition keys EFS enforces for NFS clients (EFS user guide, "Using IAM
# to control access to file systems", "EFS condition keys for clients"): "Any
# other condition keys are not enforced". A file system policy that relies on
# another (aws:PrincipalArn, say) may deny every mount or none.
_EFS_CLIENT_CONDITION_KEYS = {
    "aws:SecureTransport",
    "aws:SourceIp",
    "elasticfilesystem:AccessPointArn",
    "elasticfilesystem:AccessedViaMountTarget",
}


def test_the_file_system_policy_uses_only_condition_keys_efs_enforces():
    (filesystem,) = _resources("AWS::EFS::FileSystem").values()
    keys = {
        key
        for st in filesystem["Properties"]["FileSystemPolicy"]["Statement"]
        for operator in st.get("Condition", {}).values()
        for key in operator
    }
    assert keys and keys <= _EFS_CLIENT_CONDITION_KEYS, keys - _EFS_CLIENT_CONDITION_KEYS
    for st in filesystem["Properties"]["FileSystemPolicy"]["Statement"]:
        assert "NotPrincipal" not in st  # needs the session ARN, which Pod Identity varies


def test_the_workspace_is_mounted_only_through_its_access_point():
    """The access point pins uid/gid 1000; the file system policy makes an access point the only way in."""
    resources = _cfn()["Resources"]
    (filesystem,) = _resources("AWS::EFS::FileSystem").values()
    policy = filesystem["Properties"]["FileSystemPolicy"]
    statements = {st["Sid"]: st for st in policy["Statement"]}
    # Nothing in the file system policy allows: clients without IAM get nothing,
    # and the denials hold whatever an identity policy allows.
    assert {st["Effect"] for st in statements.values()} == {"Deny"}
    for st in statements.values():
        assert st["Principal"] == {"AWS": "*"} and st["Resource"] == "*"
    no_ap = statements["DenyWithoutAnAccessPoint"]
    assert _as_set(no_ap["Action"]) == _EFS_CLIENT
    assert no_ap["Condition"] == {"Null": {"elasticfilesystem:AccessPointArn": "true"}}
    no_tls = statements["DenyWithoutTls"]
    assert _as_set(no_tls["Action"]) == _EFS_CLIENT
    assert no_tls["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    # Root squashing: a client with UID 0 is mapped to a limited user; the
    # mount itself is not refused.
    root = statements["SquashRoot"]
    assert _as_set(root["Action"]) == {"elasticfilesystem:ClientRootAccess"}
    assert "Condition" not in root
    assert set(statements) == {
        "DenyWithoutAnAccessPoint",
        "DenyWithoutTls",
        "SquashRoot",
    }
    # The one EFS client grant in the stack: the node role, through the
    # workspace access point. (The file system policy cannot limit mounts to
    # that role; see the README.)
    inline = [
        (name, p["PolicyDocument"])
        for name, r in resources.items()
        if r["Type"] == "AWS::IAM::Role"
        for p in r["Properties"].get("Policies", [])
    ]
    separate = [
        (role, r["Properties"]["PolicyDocument"])
        for r in resources.values()
        if r["Type"] in ("AWS::IAM::RolePolicy", "AWS::IAM::Policy")
        for role in [r["Properties"].get("RoleName"), *r["Properties"].get("Roles", [])]
        if role
    ]
    grants = [
        (role, st)
        for role, doc in inline + separate
        for st in doc["Statement"]
        if _as_set(st["Action"]) & _EFS_CLIENT
    ]
    ((role, grant),) = grants
    assert role == "EfsCsiNodeRole"
    # Not the name of round 1's standalone AWS::IAM::RolePolicy on this role:
    # deleting that resource on an update would delete the inline policy.
    inline_names = [
        p["PolicyName"] for p in resources["EfsCsiNodeRole"]["Properties"].get("Policies", [])
    ]
    assert inline_names and "mount-the-workspace" not in inline_names
    (addon,) = _resources("AWS::EKS::Addon").values()
    (node,) = [
        a for a in addon["Properties"]["PodIdentityAssociations"] if a["RoleArn"] == f"{role}.Arn"
    ]
    assert node["ServiceAccount"] == "efs-csi-node-sa"
    assert _as_set(grant["Action"]) == {
        "elasticfilesystem:ClientMount",
        "elasticfilesystem:ClientWrite",
    }
    (fs_name,) = _resources("AWS::EFS::FileSystem")
    (ap_name,) = _resources("AWS::EFS::AccessPoint")
    assert grant["Resource"] == f"{fs_name}.Arn"
    assert grant["Condition"] == {
        "StringEquals": {"elasticfilesystem:AccessPointArn": f"{ap_name}.Arn"},
        "Bool": {"elasticfilesystem:AccessedViaMountTarget": "true"},
    }
    # The node's instance profile has no EFS access, so a mount without the
    # node role's credentials fails rather than falling back to it.
    node_role = resources["NodeRole"]["Properties"]
    assert "Policies" not in node_role
    assert not [p for p in node_role["ManagedPolicyArns"] if "EFS" in p or "FileSystem" in p]
    # The volume mounts as that role (iam), over TLS, through the access point.
    (volume,) = [d for d in _docs([EKS / "storage.yaml"]) if d["kind"] == "PersistentVolume"]
    assert volume["spec"]["mountOptions"] == ["iam"]  # tls is the driver's default
    assert volume["spec"]["csi"]["volumeHandle"] == "<workspace-volume-handle>"
    handle = _cfn()["Outputs"]["WorkspaceVolumeHandle"]["Value"]
    assert handle == f"${{{fs_name}}}::${{{ap_name}}}"


def test_the_eks_deploy_script_turns_on_network_policy_first_and_keeps_secrets_out():
    script = EKS / "deploy.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
    text = script.read_text()
    assert "secrets.token_hex" in text and '"${#token}" -eq 48' in text
    # In Auto Mode NetworkPolicy objects are ignored until this exists.
    enable = text.index("enable-network-policy-controller")
    assert enable < text.index('k apply -f "${HERE}/../../base/namespace.yaml"')
    assert 'DOCKER_CONFIG="${CTX}/docker" docker login' in text
    # Placeholders the script renders, and the check that none is left.
    for placeholder in (
        "<server-repository-uri>",
        "<workspace-volume-handle>",
        "<cluster-dns-ip>",
        "<provider-env-hash>",
        "<hub-tls-hash>",
        "<node-arch>",
    ):
        assert placeholder in text
    assert "unrendered placeholder" in text
    assert "CAO_AUTH" not in text


@needs_kubectl
def test_the_rendered_eks_overlay_serves_wss_and_changes_only_what_eks_needs():
    docs = _render(EKS)
    base = _render(BASE)
    runner, server = _runner(docs), _server(docs)
    env = _env(_container(runner, "runner"))
    assert env["CAO_RUNNER_SERVER_URL"]["value"] == f"wss://cao-server.cao-remote.svc:{HUB_PORT}"
    assert env["CAO_RUNNER_ALLOW_INSECURE"]["value"] == "0"
    assert env["CAO_RUNNER_CA_FILE"]["value"] == "/var/run/cao-hub-ca/ca.crt"
    base_env = _env(_container(_runner(base), "runner"))
    assert set(env) - set(base_env) == {"CAO_RUNNER_CA_FILE"}
    assert {n for n in base_env if env[n] != base_env[n]} == {"CAO_RUNNER_SERVER_URL"}
    # Runners only see the CA certificate; the key stays with the server.
    runner_volumes = {v["name"]: v for v in runner["spec"]["template"]["spec"]["volumes"]}
    assert runner_volumes["hub-ca"] == {"name": "hub-ca", "configMap": {"name": "cao-hub-ca"}}
    assert runner["spec"]["template"]["spec"]["serviceAccountName"] == "cao-runner"
    assert "serviceAccountName" not in server["spec"]["template"]["spec"]
    server_env = _env(_container(server, "cao-server"))
    assert server_env["CAO_RUNNER_TLS_CERT"]["value"] == "/var/run/cao-hub-tls/tls.crt"
    assert server_env["CAO_RUNNER_TLS_KEY"]["value"] == "/var/run/cao-hub-tls/tls.key"
    mounts = {m["name"]: m for m in _container(server, "cao-server")["volumeMounts"]}
    assert mounts["hub-tls"] == {
        "name": "hub-tls",
        "mountPath": "/var/run/cao-hub-tls",
        "readOnly": True,
    }
    server_volumes = {v["name"]: v for v in server["spec"]["template"]["spec"]["volumes"]}
    # The key file is readable by the server's user and group only.
    assert server_volumes["hub-tls"]["secret"] == {
        "secretName": "cao-hub-tls",
        "defaultMode": 0o440,
    }
    # The image is built for one architecture, which deploy.sh renders in.
    for workload in (server, runner):
        assert workload["spec"]["template"]["spec"]["nodeSelector"] == {
            "kubernetes.io/arch": "<node-arch>"
        }, workload["metadata"]["name"]
    assert "runtimeClassName" not in runner["spec"]["template"]["spec"]
    assert not [n for n in server_env if n.startswith(("AWS_", "ANTHROPIC_", "CLAUDE_"))]
    (state,) = server["spec"]["volumeClaimTemplates"]
    assert state["spec"]["storageClassName"] == "cao-gp3"
    volume = _one(docs, "PersistentVolume", "cao-remote-workspace")
    assert volume["spec"]["csi"]["driver"] == "efs.csi.aws.com"
    assert volume["spec"]["mountOptions"] == ["iam"]  # tls is the driver's default
    assert volume["spec"]["claimRef"] == {"namespace": "cao-remote", "name": "cao-remote-workspace"}
    account = _one(docs, "ServiceAccount", "cao-runner")
    assert account["automountServiceAccountToken"] is False


@needs_kubectl
def test_the_rendered_eks_overlay_opens_only_dns_and_the_pod_identity_agent():
    docs = _render(EKS)
    base = {d["metadata"]["name"]: d["spec"] for d in _render(BASE) if d["kind"] == "NetworkPolicy"}
    policies = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    assert set(policies) == set(base)
    changed = {n for n in policies if policies[n] != base[n]}
    assert changed == {"allow-dns", "runner-egress"}
    # The base rules stay; each policy gains exactly one rule.
    for name in changed:
        assert policies[name]["egress"][:-1] == base[name]["egress"]
    assert policies["allow-dns"]["egress"][-1] == {
        "to": [{"ipBlock": {"cidr": "<cluster-dns-ip>/32"}}],
        "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
    }
    assert policies["runner-egress"]["egress"][-1] == {
        "to": [{"ipBlock": {"cidr": "169.254.170.23/32"}}],
        "ports": [{"port": 80, "protocol": "TCP"}],
    }


# --- deploy.sh against stub aws, kubectl and docker ---------------------------------

STUBS = Path(__file__).parent / "fixtures/eks_deploy_stubs"


def _working_openssl():
    for candidate in ("/usr/bin/openssl", shutil.which("openssl")):
        if (
            candidate
            and subprocess.run([candidate, "version"], capture_output=True).returncode == 0
        ):
            return candidate
    return None


@pytest.fixture
def deploy(tmp_path):
    real_kubectl = shutil.which("kubectl")
    openssl = _working_openssl()
    if real_kubectl is None or openssl is None:
        pytest.skip("needs kubectl and a working openssl")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("aws", "kubectl", "docker"):
        (bin_dir / name).symlink_to(STUBS / name)
    (bin_dir / "openssl").symlink_to(openssl)
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    home.mkdir()

    def run(**extra):
        return subprocess.run(
            ["bash", str(EKS / "deploy.sh"), "cao-test"],
            env={
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "HOME": str(home),
                "STATE": str(state),
                "REAL_KUBECTL": real_kubectl,
                "STUB_PYTHON": sys.executable,
                "AWS_REGION": "ap-southeast-2",
                "CAO_IMAGE_TAG": "abc1234",
                **extra,
            },
            capture_output=True,
            text=True,
        )

    run.state = state
    run.home = home
    run.bin = bin_dir
    run.openssl = openssl
    return run


def _argv(state, name):
    path = state / f"{name}.argv"
    return path.read_text() if path.exists() else ""


def _docker_work(state):
    """The docker calls that build, log in or push (not the context lookup)."""
    return [ln for ln in _argv(state, "docker").splitlines() if not ln.startswith("context ")]


def _rendered_hashes(state):
    """The hub-tls hash on the server and on the runners as last applied."""
    hashes = {}
    for doc in yaml.safe_load_all(state.joinpath("applied.yaml").read_text()):
        if doc and doc["kind"] in ("StatefulSet", "Deployment"):
            annotations = doc["spec"]["template"]["metadata"]["annotations"]
            hashes[doc["metadata"]["name"]] = annotations["cao.awslabs.com/hub-tls"]
    return hashes


def _live_tls_hash(state):
    secret = yaml.safe_load((state / "obj-cao-hub-tls").read_text())
    ca = yaml.safe_load((state / "obj-cao-hub-ca").read_text())["data"]["ca.crt"]
    material = base64.b64decode(secret["data"]["tls.crt"]) + ca.rstrip("\n").encode() + b"\n"
    return hashlib.sha256(material).hexdigest()[:16]


def _issued(state):
    kubectl = _argv(state, "kubectl")
    return "create secret tls cao-hub-tls" in kubectl and "create configmap cao-hub-ca" in kubectl


def _fresh_argv(state):
    for name in ("kubectl", "docker", "aws"):
        (state / f"{name}.argv").unlink(missing_ok=True)


def test_deploy_renders_everything_and_keeps_secrets_off_command_lines(deploy):
    done = deploy()
    assert done.returncode == 0, done.stderr
    state = deploy.state
    applied = (state / "applied.yaml").read_text()
    # NetworkPolicy enforcement is the first thing applied, and turned on.
    first = yaml.safe_load(applied.split("\n---\n")[0])
    assert (first["kind"], first["metadata"]) == (
        "ConfigMap",
        {"name": "amazon-vpc-cni", "namespace": "kube-system"},
    )
    assert first["data"] == {"enable-network-policy-controller": "true"}
    for placeholder in (
        "<server-repository-uri>",
        "<image-tag>",
        "<workspace-volume-handle>",
        "<cluster-dns-ip>",
        "<provider-env-hash>",
        "<hub-tls-hash>",
        "<node-arch>",
    ):
        assert placeholder not in applied, placeholder
    assert (
        "111122223333.dkr.ecr.ap-southeast-2.amazonaws.com/cao-test/cao-server:abc1234" in applied
    )
    assert "fs-0123::fsap-0456" in applied and "10.100.0.10/32" in applied
    assert "cao.awslabs.com/provider-env:" in applied
    # The token: 48 hex characters, from a file, on no command line.
    token = (state / "token-file").read_text()
    assert len(token) == 48 and int(token, 16) >= 0
    assert token not in _argv(state, "kubectl") + _argv(state, "docker")
    # The registry login went to a private config that is gone, never to $HOME.
    (login,) = [ln for ln in _argv(state, "docker").splitlines() if ln.startswith("login")]
    config_dir = login.split("DOCKER_CONFIG=")[1]
    assert config_dir and not Path(config_dir).exists()
    # The push uses that login, not the user's config; the build needs none.
    (push,) = [ln for ln in _argv(state, "docker").splitlines() if ln.startswith("push")]
    assert push.split("DOCKER_CONFIG=")[1] == config_dir
    (build,) = [ln for ln in _argv(state, "docker").splitlines() if ln.startswith("build")]
    assert build.endswith("DOCKER_CONFIG=")
    assert not (deploy.home / ".docker").exists()
    # TLS: the server's Secret and the runners' CA, no CA key kept, and both
    # workloads carry the hash of what is in the cluster.
    assert _issued(state)
    assert "ca.key" not in applied and "cao-hub-ca-key" not in applied
    assert _rendered_hashes(state) == {
        "cao-server": _live_tls_hash(state),
        "cao-runner": _live_tls_hash(state),
    }
    assert "rollout restart" not in _argv(state, "kubectl")


def test_a_second_deploy_reissues_nothing_and_changes_no_pod_template(deploy):
    assert deploy().returncode == 0
    before = _rendered_hashes(deploy.state)
    _fresh_argv(deploy.state)
    (deploy.state / "token-file").unlink()
    done = deploy()
    assert done.returncode == 0, done.stderr
    kubectl = _argv(deploy.state, "kubectl")
    assert "create secret generic cao-runner-token" not in kubectl
    assert not _issued(deploy.state)
    assert _rendered_hashes(deploy.state) == before
    assert _docker_work(deploy.state) == []  # the image is already pushed


_HUB_NAMES = ("cao-server.cao-remote.svc", "cao-server.cao-remote", "cao-server")


def test_an_unrendered_placeholder_stops_the_deploy_before_the_overlay_is_applied(deploy):
    stray = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: stray}\ndata: {x: <not-rendered>}"
    done = deploy(STUB_KUSTOMIZE_APPEND=stray)
    assert done.returncode == 1
    assert "unrendered placeholder" in done.stderr and "<not-rendered>" in done.stdout
    applied = (deploy.state / "applied.yaml").read_text()
    assert "kind: StatefulSet" not in applied and "stray" not in applied
    assert "rollout status" not in _argv(deploy.state, "kubectl")


def _provider_hashes(state):
    hashes = {}
    for doc in yaml.safe_load_all(state.joinpath("applied.yaml").read_text()):
        if doc and doc["kind"] in ("StatefulSet", "Deployment"):
            annotations = doc["spec"]["template"]["metadata"]["annotations"]
            hashes[doc["metadata"]["name"]] = annotations.get("cao.awslabs.com/provider-env")
    return hashes


def test_a_model_change_rolls_the_runners_and_only_them(deploy):
    assert deploy().returncode == 0
    before = _provider_hashes(deploy.state)
    assert before["cao-server"] is None and before["cao-runner"]
    assert deploy().returncode == 0
    assert _provider_hashes(deploy.state) == before  # the same settings, no roll
    done = deploy(CAO_BEDROCK_MODEL="global.anthropic.claude-opus-4-6-v1")
    assert done.returncode == 0, done.stderr
    after = _provider_hashes(deploy.state)
    assert after["cao-server"] is None
    assert after["cao-runner"] != before["cao-runner"]
    env = yaml.safe_load((deploy.state / "obj-cao-provider-env").read_text())["data"]
    assert env == {
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "AWS_REGION": "ap-southeast-2",
        "ANTHROPIC_MODEL": "global.anthropic.claude-opus-4-6-v1",
    }
    # The region is a provider setting too.
    moved = deploy(CAO_BEDROCK_MODEL="global.anthropic.claude-opus-4-6-v1", AWS_REGION="us-east-1")
    assert moved.returncode == 0, moved.stderr
    assert _provider_hashes(deploy.state)["cao-runner"] != after["cao-runner"]


def _other_ca_cert(
    deploy, tmp_path, days=365, ca_key_usage=True, names=_HUB_NAMES, eku="serverAuth"
):
    """A CA and a server certificate it signed, as PEM text, not the deploy's own.

    By default both pass the strict check deploy.sh makes, so a test that
    changes one property (``days``) fails that check for that reason only.
    ``ca_key_usage=False`` gives the CA deploy.sh made before it set keyUsage.
    """
    run = lambda *a: subprocess.run(
        [deploy.openssl, *a], cwd=tmp_path, check=True, capture_output=True
    )
    ca_ext = ["-addext", "keyUsage=critical,keyCertSign,cRLSign"] if ca_key_usage else []
    run(
        "req",
        "-x509",
        "-new",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-days",
        str(days),
        "-subj",
        "/CN=other",
        *ca_ext,
        "-keyout",
        "o-ca.key",
        "-out",
        "o-ca.crt",
    )
    run(
        "req",
        "-new",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-subj",
        "/CN=hub",
        "-keyout",
        "o.key",
        "-out",
        "o.csr",
    )
    (tmp_path / "o.cnf").write_text(
        "subjectAltName=" + ",".join(f"DNS:{n}" for n in names) + "\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        f"extendedKeyUsage={eku}\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
    )
    run(
        "x509",
        "-req",
        "-in",
        "o.csr",
        "-CA",
        "o-ca.crt",
        "-CAkey",
        "o-ca.key",
        "-CAcreateserial",
        "-days",
        str(days),
        "-extfile",
        "o.cnf",
        "-out",
        "o.crt",
    )
    return (tmp_path / "o-ca.crt").read_text(), (tmp_path / "o.crt").read_bytes()


def _strict_verify(deploy, tmp_path, ca_pem, cert_pem):
    """``openssl verify`` as Python 3.13+ clients check the hub (VERIFY_X509_STRICT)."""
    (tmp_path / "v-ca.crt").write_text(ca_pem)
    (tmp_path / "v-tls.crt").write_bytes(cert_pem)
    return subprocess.run(
        [
            deploy.openssl,
            "verify",
            "-x509_strict",
            "-purpose",
            "sslserver",
            "-verify_hostname",
            "cao-server.cao-remote.svc",
            "-CAfile",
            str(tmp_path / "v-ca.crt"),
            str(tmp_path / "v-tls.crt"),
        ],
        capture_output=True,
        text=True,
    )


def _live_tls(state):
    secret = yaml.safe_load((state / "obj-cao-hub-tls").read_text())
    ca = yaml.safe_load((state / "obj-cao-hub-ca").read_text())
    return ca["data"]["ca.crt"], base64.b64decode(secret["data"]["tls.crt"])


def test_the_issued_tls_material_passes_strict_verification(deploy, tmp_path):
    assert deploy().returncode == 0
    ca, cert = _live_tls(deploy.state)
    done = _strict_verify(deploy, tmp_path, ca, cert)
    assert done.returncode == 0, done.stdout + done.stderr
    (tmp_path / "issued.crt").write_bytes(cert)
    (tmp_path / "issued-ca.crt").write_text(ca)
    text = lambda path, ext: subprocess.run(
        [deploy.openssl, "x509", "-noout", "-ext", ext, "-in", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    names = re.findall(r"DNS:([^,\s]+)", text(tmp_path / "issued.crt", "subjectAltName"))
    assert names == list(_HUB_NAMES)
    assert "Certificate Sign, CRL Sign" in text(tmp_path / "issued-ca.crt", "keyUsage")
    leaf = text(tmp_path / "issued.crt", "basicConstraints,keyUsage,extendedKeyUsage")
    assert "CA:FALSE" in leaf and "Digital Signature, Key Encipherment" in leaf
    assert "TLS Web Server Authentication" in leaf


@pytest.mark.parametrize(
    "conf",
    [
        "",  # empty: req then adds no basicConstraints or key IDs of its own
        # One that would make the CA a leaf if deploy.sh used it.
        "[req]\ndistinguished_name = dn\nx509_extensions = bad\n[dn]\n"
        "[bad]\nbasicConstraints = critical,CA:FALSE\nkeyUsage = digitalSignature\n",
    ],
    ids=["empty", "hostile"],
)
def test_the_issued_tls_material_does_not_depend_on_the_ambient_openssl_config(
    deploy, tmp_path, conf
):
    (tmp_path / "ambient.cnf").write_text(conf)
    done = deploy(OPENSSL_CONF=str(tmp_path / "ambient.cnf"))
    assert done.returncode == 0, done.stderr
    ca, cert = _live_tls(deploy.state)
    verified = _strict_verify(deploy, tmp_path, ca, cert)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    (tmp_path / "issued-ca.crt").write_text(ca)
    ext = subprocess.run(
        [
            deploy.openssl,
            "x509",
            "-noout",
            "-ext",
            "basicConstraints,keyUsage,subjectKeyIdentifier,authorityKeyIdentifier",
            "-in",
            str(tmp_path / "issued-ca.crt"),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "X509v3 Basic Constraints: critical" in ext and "CA:TRUE" in ext
    assert "Certificate Sign, CRL Sign" in ext
    assert "Subject Key Identifier" in ext and "Authority Key Identifier" in ext


def test_newly_issued_material_that_fails_the_check_stops_the_deploy(deploy):
    """An openssl that signs a 10-day certificate: the run must not apply it."""
    wrapper = deploy.bin / "openssl"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'case " $* " in *" -CAkey "*)\n'
        f'  exec {deploy.openssl} "$@" -days 10 ;;\n'
        "esac\n"
        f'exec {deploy.openssl} "$@"\n'
    )
    wrapper.chmod(0o755)
    done = deploy()
    assert done.returncode == 1
    assert "does not pass strict verification" in done.stderr
    assert not (deploy.state / "obj-cao-hub-tls").exists()
    assert not (deploy.state / "obj-cao-hub-ca").exists()
    assert "kind: StatefulSet" not in (deploy.state / "applied.yaml").read_text()


def test_material_from_a_ca_without_key_usage_is_issued_again(deploy, tmp_path):
    """What deploy.sh issued before its CA had keyUsage: Python 3.13+ rejects it."""
    assert deploy().returncode == 0
    ca, cert = _other_ca_cert(deploy, tmp_path, ca_key_usage=False)
    assert _strict_verify(deploy, tmp_path, ca, cert).returncode != 0
    _put(deploy.state, "cao-hub-ca", {"ca.crt": ca})
    _put(deploy.state, "cao-hub-tls", {"tls.crt": base64.b64encode(cert).decode()})
    _fresh_argv(deploy.state)
    assert deploy().returncode == 0
    assert _issued(deploy.state)
    assert _strict_verify(deploy, tmp_path, *_live_tls(deploy.state)).returncode == 0


@pytest.mark.parametrize(
    "kind", [{"names": ("cao-server.other.svc", "cao-server")}, {"eku": "clientAuth"}]
)
def test_a_certificate_the_runners_would_not_accept_is_issued_again(deploy, tmp_path, kind):
    """Another name than the runners dial, or not a TLS server certificate."""
    assert deploy().returncode == 0
    ca, cert = _other_ca_cert(deploy, tmp_path, **kind)
    assert _strict_verify(deploy, tmp_path, ca, cert).returncode != 0
    _put(deploy.state, "cao-hub-ca", {"ca.crt": ca})
    _put(deploy.state, "cao-hub-tls", {"tls.crt": base64.b64encode(cert).decode()})
    _fresh_argv(deploy.state)
    assert deploy().returncode == 0
    assert _issued(deploy.state)


def test_valid_material_from_elsewhere_is_kept(deploy, tmp_path):
    """The reuse check accepts material that passes it, so the other tests that
    replace the material fail it for their own reason only."""
    assert deploy().returncode == 0
    ca, cert = _other_ca_cert(deploy, tmp_path)
    assert _strict_verify(deploy, tmp_path, ca, cert).returncode == 0
    _put(deploy.state, "cao-hub-ca", {"ca.crt": ca})
    _put(deploy.state, "cao-hub-tls", {"tls.crt": base64.b64encode(cert).decode()})
    _fresh_argv(deploy.state)
    assert deploy().returncode == 0
    assert not _issued(deploy.state)


def _put(state, name, data):
    path = state / f"obj-{name}"
    doc = yaml.safe_load(path.read_text())
    doc["data"].update(data)
    path.write_text(yaml.safe_dump(doc))


@pytest.mark.parametrize("broken", ["ca-missing", "secret-missing", "ca-does-not-match"])
def test_tls_that_does_not_hold_together_is_issued_again_and_rolls_both(deploy, tmp_path, broken):
    assert deploy().returncode == 0
    before = _rendered_hashes(deploy.state)
    if broken == "ca-missing":
        (deploy.state / "obj-cao-hub-ca").unlink()  # a run that stopped after the Secret
    elif broken == "secret-missing":
        (deploy.state / "obj-cao-hub-tls").unlink()
    else:  # the Secret was updated, the ConfigMap update failed
        other_ca, _ = _other_ca_cert(deploy, tmp_path)
        _put(deploy.state, "cao-hub-ca", {"ca.crt": other_ca})
    _fresh_argv(deploy.state)
    done = deploy()
    assert done.returncode == 0, done.stderr
    assert _issued(deploy.state)
    after = _rendered_hashes(deploy.state)
    assert after["cao-server"] == after["cao-runner"] == _live_tls_hash(deploy.state)
    assert after != before


def test_a_certificate_close_to_expiry_is_issued_again(deploy, tmp_path):
    assert deploy().returncode == 0
    ca, cert = _other_ca_cert(deploy, tmp_path, days=10)
    _put(deploy.state, "cao-hub-ca", {"ca.crt": ca})
    _put(deploy.state, "cao-hub-tls", {"tls.crt": base64.b64encode(cert).decode()})
    _fresh_argv(deploy.state)
    assert deploy().returncode == 0
    assert _issued(deploy.state)


def test_material_issued_by_a_run_that_failed_still_rolls_the_workloads(deploy):
    assert deploy().returncode == 0
    first = _rendered_hashes(deploy.state)
    (deploy.state / "obj-cao-hub-tls").unlink()
    _fresh_argv(deploy.state)
    # New material is issued, then applying the overlay fails.
    failed = deploy(STUB_APPLY_FAILS_ON="kind: StatefulSet")
    assert failed.returncode != 0 and _issued(deploy.state)
    _fresh_argv(deploy.state)
    done = deploy()
    assert done.returncode == 0, done.stderr
    assert not _issued(deploy.state)  # what the failed run issued holds together
    after = _rendered_hashes(deploy.state)
    assert after["cao-server"] == after["cao-runner"] == _live_tls_hash(deploy.state)
    assert after != first  # so the pod templates change and both roll


def test_the_default_tag_names_the_build_content_and_is_stable(deploy):
    done = deploy(CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    assert "--no-cache" not in _argv(deploy.state, "docker")
    commit = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    tag = (deploy.state / "image").read_text()
    assert re.fullmatch(rf"{commit}-[0-9a-f]{{12}}-amd64", tag), tag
    _fresh_argv(deploy.state)
    assert deploy(CAO_IMAGE_TAG="").returncode == 0
    assert _docker_work(deploy.state) == []  # same content, same tag, no new build
    assert f"imageTag={tag}" in _argv(deploy.state, "aws")


def test_a_rebuild_pushes_a_new_image_for_the_same_content(deploy):
    assert deploy(CAO_IMAGE_TAG="").returncode == 0
    content_tag = (deploy.state / "image").read_text()
    _fresh_argv(deploy.state)
    done = deploy(CAO_IMAGE_TAG="", CAO_IMAGE_REBUILD="1")
    assert done.returncode == 0, done.stderr
    tag = (deploy.state / "image").read_text()
    assert re.fullmatch(rf"{re.escape(content_tag)}-r[0-9]{{14}}", tag), tag
    (build,) = [ln for ln in _argv(deploy.state, "docker").splitlines() if ln.startswith("build")]
    assert "--pull" in build.split() and "--no-cache" in build.split()
    assert f"cao-server:{tag}" in (deploy.state / "applied.yaml").read_text()


def _images(state):
    """The image of each workload as last applied."""
    images = {}
    for doc in yaml.safe_load_all(state.joinpath("applied.yaml").read_text()):
        if doc and doc["kind"] in ("StatefulSet", "Deployment"):
            (container,) = doc["spec"]["template"]["spec"]["containers"]
            images[doc["metadata"]["name"]] = container["image"]
    return images


def test_a_plain_run_after_a_rebuild_keeps_the_rebuilt_image(deploy):
    assert deploy(CAO_IMAGE_TAG="").returncode == 0
    content_tag = (deploy.state / "image").read_text()
    assert deploy(CAO_IMAGE_TAG="", CAO_IMAGE_REBUILD="1").returncode == 0
    rebuilt = (deploy.state / "image").read_text()
    assert rebuilt != content_tag
    _fresh_argv(deploy.state)
    # E.g. the README's TLS rotation or a model change: the content tag is
    # still in the repository, but the pods stay on the rebuild.
    (deploy.state / "obj-cao-hub-tls").unlink()
    done = deploy(CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    assert _docker_work(deploy.state) == []
    assert f"imageTag={rebuilt}" in _argv(deploy.state, "aws")
    assert {i.rsplit(":", 1)[1] for i in _images(deploy.state).values()} == {rebuilt}
    # An explicit tag still wins over the live image.
    assert deploy(CAO_IMAGE_TAG=content_tag).returncode == 0
    assert {i.rsplit(":", 1)[1] for i in _images(deploy.state).values()} == {content_tag}


def test_a_live_image_of_other_content_or_tag_is_not_kept(deploy):
    assert deploy(CAO_IMAGE_TAG="").returncode == 0
    content_tag = (deploy.state / "image").read_text()
    repo = "111122223333.dkr.ecr.ap-southeast-2.amazonaws.com/cao-test/cao-server"
    applied = deploy.state / "applied.yaml"
    for live in (
        f"{repo}:abc1234-000000000000-r20260101000000",  # a rebuild of other content
        # a rebuild of the same content for the other architecture
        f"{repo}:{content_tag.removesuffix('-amd64')}-arm64-r20260101000000",
        f"{repo}:{content_tag}-r2026",  # not a rebuild suffix
        f"{repo}:{content_tag}-r20260101000000x",
        f"other.example/cao-server:{content_tag}-r20260101000000",  # another repository
    ):
        applied.write_text(applied.read_text().replace(f"{repo}:{content_tag}", live))
        done = deploy(CAO_IMAGE_TAG="")
        assert done.returncode == 0, done.stderr
        assert set(_images(deploy.state).values()) == {f"{repo}:{content_tag}"}, live


def test_an_unknown_rebuild_value_is_refused(deploy):
    done = deploy(CAO_IMAGE_REBUILD="yes")
    assert done.returncode == 2
    assert "CAO_IMAGE_REBUILD" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


def test_the_context_digest_follows_content_and_skips_bytecode(tmp_path):
    script = EKS / "context-digest.py"
    root = tmp_path / "repo"
    for rel in (
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "NOTICE",
        "scripts/hatch_build_tui_tag.py",
        "src/pkg/mod.py",
        "examples/cao-clusters/kubernetes/eks/Dockerfile",
        "test/providers/fixtures/bin/mock_cli",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel)
    digest = lambda: subprocess.run(
        [sys.executable, str(script), str(root)], capture_output=True, text=True, check=True
    ).stdout.strip()
    first = digest()
    assert re.fullmatch(r"[0-9a-f]{12}", first) and digest() == first
    (root / "src/pkg/__pycache__").mkdir()
    (root / "src/pkg/__pycache__/mod.cpython-312.pyc").write_bytes(b"x")
    (root / "src/pkg/stale.pyc").write_bytes(b"x")
    (root / "unrelated.txt").write_text("not in the image")
    assert digest() == first
    (root / "src/pkg/new.py").write_text("untracked, but copied into the image")
    second = digest()
    assert second != first
    (root / "src/pkg/new.py").chmod(0o755)
    third = digest()
    assert third != second
    # An edit that keeps the path and the mode (the usual uncommitted change).
    (root / "src/pkg/mod.py").write_text("src/pkg/mod.py, edited")
    fourth = digest()
    assert fourth != third
    # A rename that keeps the content.
    (root / "src/pkg/mod.py").rename(root / "src/pkg/moved.py")
    assert digest() != fourth
    # A change to the Dockerfile itself, or to a file it copies outside src/.
    fifth = digest()
    (root / "examples/cao-clusters/kubernetes/eks/Dockerfile").write_text("FROM other")
    sixth = digest()
    assert sixth != fifth
    (root / "test/providers/fixtures/bin/mock_cli").write_text("edited")
    assert digest() != sixth
    (root / "LICENSE").unlink()
    assert (
        subprocess.run([sys.executable, str(script), str(root)], capture_output=True).returncode
        != 0
    )


def test_the_context_digest_covers_exactly_what_the_dockerfile_copies():
    """PATHS must follow the Dockerfile: a source missing from it would not change the tag."""
    import runpy

    paths = set(runpy.run_path(str(EKS / "context-digest.py"))["PATHS"])
    dockerfile = REPO / "examples/cao-clusters/kubernetes/eks/Dockerfile"
    sources = set()
    for line in dockerfile.read_text().splitlines():
        words = line.split()
        if words[:1] != ["COPY"] or any(w.startswith("--from") for w in words):
            continue
        sources.update(w.rstrip("/") for w in words[1:-1] if not w.startswith("--"))
    assert sources, "no COPY from the build context found"
    covered = lambda src: any(src == p or src.startswith(p + "/") for p in paths)
    assert {s for s in sources if not covered(s)} == set()
    # Nothing extra, except the Dockerfile's own directory (the Dockerfile,
    # and entrypoint.sh, which it copies).
    eks_dir = dockerfile.parent.relative_to(REPO).as_posix()
    assert paths - sources == {eks_dir}
    for path in paths:
        assert (REPO / path).exists(), path


def test_an_image_lookup_error_stops_the_deploy_before_any_build(deploy):
    done = deploy(STUB_ECR_FAILS="1")
    assert done.returncode == 1
    assert "could not look up image" in done.stderr and "AccessDeniedException" in done.stderr
    assert _docker_work(deploy.state) == []


def test_deploy_checks_the_endpoint_with_the_exact_query(deploy):
    assert deploy().returncode == 0
    (call,) = [ln for ln in _argv(deploy.state, "aws").splitlines() if "describe-cluster" in ln]
    assert call == (
        "eks describe-cluster --name cao-test --query "
        "contains(cluster.resourcesVpcConfig.publicAccessCidrs, '0.0.0.0/0') --output text"
    )


def test_deploy_refuses_a_cluster_whose_api_endpoint_is_open(deploy):
    done = deploy(STUB_OPEN_ENDPOINT="1")
    assert done.returncode == 1
    assert "0.0.0.0/0" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()  # nothing was applied


@pytest.mark.parametrize("answer", ["None", "true", "false", "False False"])
def test_deploy_refuses_an_endpoint_answer_other_than_false(deploy, answer):
    """Fail closed: only the exact answer False lets the deploy go on."""
    done = deploy(STUB_ENDPOINT_ANSWER=answer)
    assert done.returncode == 1, answer
    assert "0.0.0.0/0" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


def test_deploy_stops_when_the_endpoint_cannot_be_read(deploy):
    done = deploy(STUB_DESCRIBE_CLUSTER_FAILS="1")
    assert done.returncode == 1
    assert "could not read cluster cao-test" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


# --- Nitro Sandboxes (overlays/eks-sandbox) and the node architecture ----------------

_SANDBOX_ANNOTATIONS = {
    "sandbox.amazonaws.com/dns-packets-per-second": "512",
    "sandbox.amazonaws.com/ingress-bandwidth": "1G",
    "sandbox.amazonaws.com/egress-bandwidth": "1G",
    "sandbox.amazonaws.com/ingress-packets-per-second": "15000",
    "sandbox.amazonaws.com/egress-packets-per-second": "15000",
    "sandbox.amazonaws.com/conntrack-limit": "4096",
    "sandbox.amazonaws.com/overlay-disk-bandwidth": "1G",
    "sandbox.amazonaws.com/overlay-disk-iops": "3000",
}
# deploy.sh renders the memory from CAO_RUNNER_MEMORY (default 2Gi).
_SANDBOX_RESOURCES = {"cpu": "2", "memory": "<runner-memory>", "ephemeral-storage": "4Gi"}


def _without_sandbox_changes(docs):
    """The documents with the fields the sandbox overlay sets taken out."""
    out = []
    for doc in docs:
        doc = yaml.safe_load(yaml.safe_dump(doc))
        if doc["kind"] == "NetworkPolicy" and doc["metadata"]["name"] == "runner-egress":
            egress = doc["spec"]["egress"]
            if {"port": 2049, "protocol": "TCP"} in egress[-1].get("ports", []):
                egress.pop()
        if doc["kind"] == "Deployment":
            template = doc["spec"]["template"]
            annotations = template["metadata"]["annotations"]
            for key in [k for k in annotations if k.startswith("sandbox.amazonaws.com/")]:
                del annotations[key]
            template["spec"].pop("runtimeClassName", None)
            template["spec"].pop("affinity")
            doc["spec"].pop("strategy")
            for container in template["spec"]["containers"]:
                container.pop("resources")
        out.append(doc)
    return out


@needs_kubectl
def test_the_sandbox_overlay_isolates_only_the_runners_and_changes_nothing_else():
    eks, sandbox = _render(EKS), _render(EKS_SANDBOX)
    runner, server = _runner(sandbox), _server(sandbox)
    spec = runner["spec"]["template"]["spec"]
    assert spec["runtimeClassName"] == "isolated-sandbox"
    # cao-server stays an ordinary pod, and nothing else gets a runtime class.
    assert "runtimeClassName" not in server["spec"]["template"]["spec"]
    assert [
        w["metadata"]["name"]
        for w in _workloads(sandbox)
        if "runtimeClassName" in w["spec"]["template"]["spec"]
    ] == ["cao-runner"]
    # The VM is sized from the requests and cannot be resized: limits equal them.
    resources = _container(runner, "runner")["resources"]
    assert resources == {"requests": _SANDBOX_RESOURCES, "limits": _SANDBOX_RESOURCES}
    # Everything outside what the overlay sets is the EKS overlay's.
    assert _without_sandbox_changes(sandbox) == _without_sandbox_changes(eks)
    assert server == _server(eks)


@needs_kubectl
def test_the_sandbox_limits_are_on_the_pod_template_not_the_deployment():
    runner = _runner(_render(EKS_SANDBOX))
    annotations = runner["spec"]["template"]["metadata"]["annotations"]
    assert {k: v for k, v in annotations.items() if k.startswith("sandbox.")} == (
        _SANDBOX_ANNOTATIONS
    )
    # On the Deployment's own metadata they would be accepted and ignored.
    assert not [k for k in runner["metadata"].get("annotations", {}) if k.startswith("sandbox.")]
    # Bandwidth and packet rate are separate buckets: both raised, or neither helps.
    for way in ("ingress", "egress"):
        assert annotations[f"sandbox.amazonaws.com/{way}-bandwidth"] != "100M"
        assert annotations[f"sandbox.amazonaws.com/{way}-packets-per-second"] != "1500"
    assert int(annotations["sandbox.amazonaws.com/dns-packets-per-second"]) <= 512


@needs_kubectl
def test_sandboxed_runners_spread_and_the_rollout_can_surge():
    runner = _runner(_render(EKS_SANDBOX))
    anti = runner["spec"]["template"]["spec"]["affinity"]["podAntiAffinity"]
    assert "requiredDuringSchedulingIgnoredDuringExecution" not in anti
    (term,) = anti["preferredDuringSchedulingIgnoredDuringExecution"]
    assert term["weight"] == 100
    assert term["podAffinityTerm"] == {
        "topologyKey": "kubernetes.io/hostname",
        "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "cao-runner"}},
    }
    # With a preference a surge pod can schedule, so keep every runner until
    # its replacement is ready.
    assert runner["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
    }


def test_the_arm64_node_pool_allows_only_graviton_families_that_run_sandboxes():
    (pool,) = _docs([EKS / "nodepool-arm64.yaml"])
    assert (pool["apiVersion"], pool["kind"], pool["metadata"]["name"]) == (
        "karpenter.sh/v1",
        "NodePool",
        "cao-arm64",
    )
    assert "namespace" not in pool["metadata"]  # cluster-scoped
    template = pool["spec"]["template"]["spec"]
    assert template["nodeClassRef"] == {
        "group": "eks.amazonaws.com",
        "kind": "NodeClass",
        "name": "default",
    }
    requirements = {r["key"]: r for r in template["requirements"]}
    assert requirements["kubernetes.io/arch"] == {
        "key": "kubernetes.io/arch",
        "operator": "In",
        "values": ["arm64"],
    }
    assert requirements["karpenter.sh/capacity-type"]["values"] == ["on-demand"]
    families = requirements["eks.amazonaws.com/instance-family"]
    assert families["operator"] == "In"
    # Exactly the Graviton C, M and R families in the EC2 list of instance
    # types that support Nitro Sandboxes.
    assert sorted(families["values"]) == sorted(
        [f"{c}6g{s}" for c in "cmr" for s in ("", "d")]
        + ["c6gn"]
        + [f"{c}7g{s}" for c in "cmr" for s in ("", "d")]
        + ["c7gn"]
        + [f"{c}8g{s}" for c in "cmr" for s in ("", "b", "d", "n")]
        + [f"{c}9g{s}" for c in "cmr" for s in ("", "d")]
    )
    # medium (1 vCPU) and metal are not supported; a 2-vCPU sandbox needs 4.
    cpus = requirements["eks.amazonaws.com/instance-cpu"]
    assert cpus["operator"] == "In" and sorted(int(c) for c in cpus["values"]) == [4, 8, 16, 32]
    assert pool["spec"]["disruption"]["consolidationPolicy"] == "WhenEmpty"
    assert pool["spec"]["limits"]


def test_the_stack_defaults_to_a_kubernetes_version_that_runs_sandboxes():
    default = _cfn()["Parameters"]["KubernetesVersion"]["Default"]
    major, minor = (int(p) for p in default.split("."))
    assert (major, minor) >= (1, 36)


def _applied_docs(state):
    return [d for d in yaml.safe_load_all(state.joinpath("applied.yaml").read_text()) if d]


def _last_workloads(state):
    workloads = {}
    for doc in _applied_docs(state):
        if doc["kind"] in ("StatefulSet", "Deployment"):
            workloads[doc["metadata"]["name"]] = doc
    return workloads


def _build_line(state):
    (build,) = [ln for ln in _argv(state, "docker").splitlines() if ln.startswith("build")]
    return build.split()


def test_a_plain_deploy_stays_ordinary_amd64_pods_with_no_node_pool(deploy):
    done = deploy(CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    workloads = _last_workloads(deploy.state)
    for workload in workloads.values():
        spec = workload["spec"]["template"]["spec"]
        assert spec["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
        assert "runtimeClassName" not in spec
    assert "requiredDuringSchedulingIgnoredDuringExecution" in (
        workloads["cao-runner"]["spec"]["template"]["spec"]["affinity"]["podAntiAffinity"]
    )
    assert not [d for d in _applied_docs(deploy.state) if d["kind"] == "NodePool"]
    assert "linux/amd64" in _build_line(deploy.state)
    # No sandbox check is made, so plain EKS works on any version.
    aws = _argv(deploy.state, "aws")
    assert "cluster.version" not in aws and "describe-addon" not in aws


def test_a_plain_deploy_ignores_the_cluster_version(deploy):
    done = deploy(STUB_K8S_VERSION="1.30", STUB_EFS_ADDON_VERSION="v2.0.0-eksbuild.1")
    assert done.returncode == 0, done.stderr


def test_a_sandbox_deploy_isolates_the_runners_on_graviton_by_default(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    workloads = _last_workloads(deploy.state)
    runner = workloads["cao-runner"]["spec"]["template"]
    server = workloads["cao-server"]["spec"]["template"]
    assert runner["spec"]["runtimeClassName"] == "isolated-sandbox"
    assert "runtimeClassName" not in server["spec"]
    assert {
        k: v for k, v in runner["metadata"]["annotations"].items() if k.startswith("sandbox.")
    } == _SANDBOX_ANNOTATIONS
    for template in (runner, server):
        assert template["spec"]["nodeSelector"] == {"kubernetes.io/arch": "arm64"}
    assert "linux/arm64" in _build_line(deploy.state)
    assert (deploy.state / "image").read_text().endswith("-arm64")
    # The node pool goes in before the overlay that needs it.
    applied = (deploy.state / "applied.yaml").read_text()
    assert applied.index("kind: NodePool") < applied.index("kind: Deployment")


def test_a_sandbox_on_amd64_uses_the_built_in_pool(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="amd64", CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    runner = _last_workloads(deploy.state)["cao-runner"]["spec"]["template"]["spec"]
    assert runner["runtimeClassName"] == "isolated-sandbox"
    assert runner["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
    assert not [d for d in _applied_docs(deploy.state) if d["kind"] == "NodePool"]
    assert "linux/amd64" in _build_line(deploy.state)
    assert (deploy.state / "image").read_text().endswith("-amd64")


def test_arm64_without_a_sandbox_gets_the_node_pool_and_ordinary_pods(deploy):
    done = deploy(CAO_ARCH="arm64", CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    for workload in _last_workloads(deploy.state).values():
        spec = workload["spec"]["template"]["spec"]
        assert spec["nodeSelector"] == {"kubernetes.io/arch": "arm64"}
        assert "runtimeClassName" not in spec
    assert [d["metadata"]["name"] for d in _applied_docs(deploy.state) if d["kind"] == "NodePool"]
    assert "linux/arm64" in _build_line(deploy.state)
    assert "cluster.version" not in _argv(deploy.state, "aws")


@pytest.mark.parametrize(
    "variable,value",
    [
        ("CAO_EKS_SANDBOX", "yes"),
        ("CAO_EKS_SANDBOX", "true"),
        ("CAO_EKS_SANDBOX", "2"),
        ("CAO_ARCH", "x86_64"),
        ("CAO_ARCH", "aarch64"),
        ("CAO_ARCH", "ARM64"),
        ("CAO_ARCH", "arm64 "),
    ],
)
def test_an_unknown_sandbox_or_arch_value_is_refused(deploy, variable, value):
    done = deploy(**{variable: value})
    assert done.returncode == 2, done.stderr
    assert variable in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()
    assert _docker_work(deploy.state) == []


@pytest.mark.parametrize("arch", [None, ""])
def test_a_sandbox_refuses_a_pinned_tag_without_an_arch(deploy, arch):
    """A pinned tag's platform is not read, and images pushed before tags named
    an architecture are amd64: in a sandbox, whose default is arm64, the tag
    needs CAO_ARCH beside it. Refused before any AWS, cluster or docker call."""
    extra = {} if arch is None else {"CAO_ARCH": arch}
    done = deploy(CAO_EKS_SANDBOX="1", CAO_IMAGE_TAG="abc1234", **extra)
    assert done.returncode == 2, done.stderr
    assert "CAO_IMAGE_TAG=abc1234" in done.stderr
    assert "CAO_ARCH=amd64" in done.stderr and "CAO_ARCH=arm64" in done.stderr
    assert "amd64" in done.stderr.split("CAO_ARCH=amd64")[0]  # why: old images
    assert not (deploy.state / "calls").exists()
    for name in ("aws", "kubectl", "docker"):
        assert _argv(deploy.state, name) == "", name


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_a_sandbox_takes_a_pinned_tag_with_an_explicit_arch(deploy, arch):
    (deploy.state / "images").write_text("abc1234\n")
    done = deploy(CAO_EKS_SANDBOX="1", CAO_IMAGE_TAG="abc1234", CAO_ARCH=arch)
    assert done.returncode == 0, done.stderr
    assert "already pushed" in done.stdout
    workloads = _last_workloads(deploy.state)
    for workload in workloads.values():
        spec = workload["spec"]["template"]["spec"]
        assert spec["nodeSelector"] == {"kubernetes.io/arch": arch}
        assert spec["containers"][0]["image"].endswith(":abc1234")
    assert workloads["cao-runner"]["spec"]["template"]["spec"]["runtimeClassName"] == (
        "isolated-sandbox"
    )


@pytest.mark.parametrize("sandbox", ["", "0"])
def test_plain_eks_takes_a_pinned_tag_without_an_arch(deploy, sandbox):
    """Plain EKS keeps its amd64 default, which is what a pinned tag from before
    the architecture suffix holds, so existing pins need no CAO_ARCH."""
    (deploy.state / "images").write_text("abc1234\n")
    done = deploy(CAO_EKS_SANDBOX=sandbox, CAO_IMAGE_TAG="abc1234")
    assert done.returncode == 0, done.stderr
    assert "already pushed" in done.stdout
    for workload in _last_workloads(deploy.state).values():
        spec = workload["spec"]["template"]["spec"]
        assert spec["nodeSelector"] == {"kubernetes.io/arch": "amd64"}
        assert spec["containers"][0]["image"].endswith(":abc1234")


def _runner_memory(state):
    resources = _container(_last_workloads(state)["cao-runner"], "runner")["resources"]
    return resources["requests"].get("memory"), resources["limits"].get("memory")


@needs_kubectl
def test_a_plain_eks_runner_requests_1gi_and_its_limit_is_rendered():
    resources = _container(_runner(_render(EKS)), "runner")["resources"]
    assert resources["requests"] == {"cpu": "250m", "memory": "1Gi"}
    assert resources["limits"] == {"memory": "<runner-memory>"}


def test_a_plain_eks_runner_requests_1gi_and_may_burst_to_2gi(deploy):
    done = deploy()
    assert done.returncode == 0, done.stderr
    assert _runner_memory(deploy.state) == ("1Gi", "2Gi")


def test_a_sandboxed_runner_gets_2gi_by_default(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64")
    assert done.returncode == 0, done.stderr
    assert _runner_memory(deploy.state) == ("2Gi", "2Gi")


@pytest.mark.parametrize("memory", ["1536Mi", "3Gi"])
def test_runner_memory_sizes_a_sandboxed_runner(deploy, memory):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", CAO_RUNNER_MEMORY=memory)
    assert done.returncode == 0, done.stderr
    assert _runner_memory(deploy.state) == (memory, memory)


@pytest.mark.parametrize("memory", ["2G", "2", "0Gi", "02Gi", "1.5Gi", "2gi", "2Gi ", "-1Gi"])
def test_an_unknown_runner_memory_is_refused(deploy, memory):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", CAO_RUNNER_MEMORY=memory)
    assert done.returncode == 2, done.stderr
    assert "CAO_RUNNER_MEMORY" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()
    assert _docker_work(deploy.state) == []


@pytest.mark.parametrize("sandbox", ["", "0"])
@pytest.mark.parametrize("memory", ["3Gi", "1536Mi", "1Gi", "1024Mi"])
def test_runner_memory_sets_the_plain_eks_limit(deploy, sandbox, memory):
    done = deploy(CAO_EKS_SANDBOX=sandbox, CAO_RUNNER_MEMORY=memory)
    assert done.returncode == 0, done.stderr
    assert _runner_memory(deploy.state) == ("1Gi", memory)


@pytest.mark.parametrize("memory", ["512Mi", "1023Mi", "1Mi"])
def test_a_plain_eks_limit_below_the_request_is_refused(deploy, memory):
    done = deploy(CAO_RUNNER_MEMORY=memory)
    assert done.returncode == 2, done.stderr
    assert "at least" in done.stderr and "1Gi request" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()
    assert _docker_work(deploy.state) == []


def test_a_sandboxed_runner_may_ask_for_less_than_1gi(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", CAO_RUNNER_MEMORY="768Mi")
    assert done.returncode == 0, done.stderr
    assert _runner_memory(deploy.state) == ("768Mi", "768Mi")


@pytest.mark.parametrize("version", ["1.35", "1.9", "0.40", "None", "", "1.36.1", "v1.37"])
def test_a_sandbox_deploy_refuses_a_cluster_older_than_1_36(deploy, version):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_K8S_VERSION=version)
    assert done.returncode == 1, (version, done.stderr)
    assert "1.36 or later" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()
    assert _docker_work(deploy.state) == []


@pytest.mark.parametrize("version", ["1.36", "1.37", "1.40", "2.0"])
def test_a_sandbox_deploy_takes_1_36_or_later(deploy, version):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_K8S_VERSION=version)
    assert done.returncode == 0, (version, done.stderr)
    assert (
        "eks describe-cluster --name cao-test --query cluster.version --output text"
        in _argv(deploy.state, "aws").splitlines()
    )


def test_a_sandbox_deploy_stops_when_the_version_cannot_be_read(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_K8S_VERSION_FAILS="1")
    assert done.returncode == 1
    assert "could not read cluster cao-test's Kubernetes version" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


@pytest.mark.parametrize(
    "version", ["v3.4.9-eksbuild.1", "v2.9.0-eksbuild.1", "v0.5.0", "3.5.0", "None", ""]
)
def test_a_sandbox_deploy_refuses_an_efs_driver_older_than_3_5(deploy, version):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_EFS_ADDON_VERSION=version)
    assert done.returncode == 1, (version, done.stderr)
    assert "3.5.0 or later" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


@pytest.mark.parametrize("version", ["v3.5.0-eksbuild.1", "v3.10.2-eksbuild.1", "v4.0.0"])
def test_a_sandbox_deploy_takes_an_efs_driver_of_3_5_or_later(deploy, version):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_EFS_ADDON_VERSION=version)
    assert done.returncode == 0, (version, done.stderr)


def test_a_sandbox_deploy_stops_when_the_efs_driver_cannot_be_read(deploy):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_EFS_ADDON_FAILS="1")
    assert done.returncode == 1
    assert "could not read cluster cao-test's aws-efs-csi-driver add-on version" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()


def _docker_calls(state):
    """Per docker command, its DOCKER_HOST, DOCKER_CONTEXT and the daemon it
    reached as the stub resolves it (the last call of each command wins)."""
    path = state / "docker.host"
    lines = path.read_text().splitlines() if path.exists() else []
    out = {}
    for line in lines:
        command, host, context, daemon = line.split(" ", 3)
        out[command] = (
            host.removeprefix("DOCKER_HOST="),
            context.removeprefix("DOCKER_CONTEXT="),
            daemon.removeprefix("daemon="),
        )
    return out


# The one context lookup: the selected context, by `docker context inspect`
# with no name, which Docker CLI 19.03 and later have (`context show` needs
# 23.0). As the stub logs it, with the user's own DOCKER_CONFIG.
_CONTEXT_LOOKUP = "context inspect --format {{.Name}} {{.Endpoints.docker.Host}} DOCKER_CONFIG="


def _context_calls(state):
    return [ln for ln in _argv(state, "docker").splitlines() if ln.startswith("context ")]


def _docker_env(state):
    return {c: (host, context) for c, (host, context, _) in _docker_calls(state).items()}


def _daemons(state):
    """The daemon each of build, login and push reached."""
    calls = _docker_calls(state)
    return {c: calls[c][2] for c in ("build", "login", "push")}


def _docker_hosts(state):
    return {command: host for command, (host, _) in _docker_env(state).items()}


def _image_commands_use_one_daemon(state, host):
    env = _docker_env(state)
    for command in ("build", "login", "push"):
        assert env[command] == (host, ""), (command, env[command])


def test_docker_context_selects_the_daemon_for_build_login_and_push(deploy):
    done = deploy(
        CAO_IMAGE_TAG="",
        DOCKER_CONTEXT="arm-builder",
        STUB_DOCKER_CONTEXT_HOST="ssh://builder@arm-host",
    )
    assert done.returncode == 0, done.stderr
    assert _context_calls(deploy.state) == [_CONTEXT_LOOKUP]
    assert _docker_env(deploy.state)["context"] == ("", "arm-builder")
    _image_commands_use_one_daemon(deploy.state, "ssh://builder@arm-host")


def test_an_explicit_docker_host_wins_over_docker_context(deploy):
    done = deploy(
        CAO_IMAGE_TAG="",
        DOCKER_HOST="ssh://builder@arm-host",
        DOCKER_CONTEXT="remote-tls",
        STUB_DOCKER_CONTEXT_HOST="tcp://builder:2376",
    )
    assert done.returncode == 0, done.stderr
    assert "context inspect" not in _argv(deploy.state, "docker")
    _image_commands_use_one_daemon(deploy.state, "ssh://builder@arm-host")


def test_docker_context_default_uses_the_default_daemon(deploy):
    done = deploy(CAO_IMAGE_TAG="", DOCKER_CONTEXT="default")
    assert done.returncode == 0, done.stderr
    assert _context_calls(deploy.state) == [_CONTEXT_LOOKUP]
    assert _docker_env(deploy.state)["context"] == ("", "default")
    _image_commands_use_one_daemon(deploy.state, "unix:///var/run/docker.sock")


def test_docker_context_default_wins_over_a_remote_current_context(deploy):
    """DOCKER_CONTEXT=default, while the user's config has a remote current
    context: build, login and push all reach the default daemon."""
    done = deploy(
        CAO_IMAGE_TAG="",
        DOCKER_CONTEXT="default",
        STUB_DOCKER_CONTEXT="remote-ssh",  # the current context in the user's config
        STUB_DOCKER_CONTEXT_HOST="ssh://builder@arm-host",
        STUB_DOCKER_DEFAULT_HOST="unix:///run/user/1000/docker.sock",
    )
    assert done.returncode == 0, done.stderr
    assert _daemons(deploy.state) == dict.fromkeys(
        ("build", "login", "push"), "unix:///run/user/1000/docker.sock"
    )


@pytest.mark.parametrize(
    "env,daemon",
    [
        ({}, "unix:///var/run/docker.sock"),  # default current context
        ({"STUB_DOCKER_CONTEXT": "remote-ssh"}, "ssh://builder@arm-host"),
        ({"DOCKER_CONTEXT": "remote-ssh"}, "ssh://builder@arm-host"),
        (
            {"DOCKER_CONTEXT": "default", "STUB_DOCKER_CONTEXT": "remote-ssh"},
            "unix:///var/run/docker.sock",
        ),
        (
            {"DOCKER_HOST": "ssh://other@host", "STUB_DOCKER_CONTEXT": "remote-ssh"},
            "ssh://other@host",
        ),
    ],
)
def test_build_login_and_push_reach_one_daemon(deploy, env, daemon):
    done = deploy(CAO_IMAGE_TAG="", STUB_DOCKER_CONTEXT_HOST="ssh://builder@arm-host", **env)
    assert done.returncode == 0, done.stderr
    assert _daemons(deploy.state) == dict.fromkeys(("build", "login", "push"), daemon)


def test_docker_context_that_may_need_tls_is_refused_before_anything(deploy):
    done = deploy(DOCKER_CONTEXT="remote-tls", STUB_DOCKER_CONTEXT_HOST="tcp://builder:2376")
    assert done.returncode == 1
    assert "docker context remote-tls" in done.stderr
    assert _cluster_changes(deploy.state) == []
    assert not (deploy.state / "applied.yaml").exists()


def test_an_active_docker_context_is_followed_by_build_login_and_push(deploy):
    done = deploy(
        CAO_IMAGE_TAG="",
        STUB_DOCKER_CONTEXT="desktop-linux",
        STUB_DOCKER_CONTEXT_HOST="unix:///home/u/.docker/run/docker.sock",
    )
    assert done.returncode == 0, done.stderr
    hosts = _docker_hosts(deploy.state)
    for command in ("build", "login", "push"):
        assert hosts[command] == "unix:///home/u/.docker/run/docker.sock", command


@pytest.mark.parametrize("endpoint", ["tcp://builder:2376", ""])
def test_a_docker_context_that_may_need_tls_is_refused_before_anything_is_applied(deploy, endpoint):
    done = deploy(STUB_DOCKER_CONTEXT="remote-tls", STUB_DOCKER_CONTEXT_HOST=endpoint)
    assert done.returncode == 1
    assert "docker context remote-tls" in done.stderr and "DOCKER_HOST" in done.stderr
    assert _cluster_changes(deploy.state) == []
    assert not (deploy.state / "applied.yaml").exists()
    docker = _argv(deploy.state, "docker")
    assert "build" not in docker and "push" not in docker


def test_the_default_context_is_pinned_as_docker_host(deploy):
    assert deploy(CAO_IMAGE_TAG="").returncode == 0
    hosts = _docker_hosts(deploy.state)
    assert {hosts[c] for c in ("build", "login", "push")} == {"unix:///var/run/docker.sock"}
    assert _context_calls(deploy.state) == [_CONTEXT_LOOKUP]


@pytest.mark.parametrize("selected", ["current", "DOCKER_CONTEXT"])
def test_a_context_name_with_spaces_is_resolved_whole(deploy, selected):
    """The lookup prints the name, a space and the endpoint; a name with spaces
    in it still gives the whole endpoint, and the refusal the whole name."""
    name = "arm builder 2"
    pick = {"STUB_DOCKER_CONTEXT": name} if selected == "current" else {"DOCKER_CONTEXT": name}
    done = deploy(CAO_IMAGE_TAG="", STUB_DOCKER_CONTEXT_HOST="ssh://builder@arm-host", **pick)
    assert done.returncode == 0, done.stderr
    assert _context_calls(deploy.state) == [_CONTEXT_LOOKUP]
    _image_commands_use_one_daemon(deploy.state, "ssh://builder@arm-host")
    _fresh_argv(deploy.state)
    for record in ("docker.host", "images", "image"):
        (deploy.state / record).unlink()  # so the next run builds again
    refused = deploy(CAO_IMAGE_TAG="", STUB_DOCKER_CONTEXT_HOST="tcp://builder:2376", **pick)
    assert refused.returncode == 1
    assert f"docker context {name} uses tcp://builder:2376," in refused.stderr
    assert _docker_work(deploy.state) == []


def test_the_context_lookup_needs_no_docker_context_show(deploy, tmp_path):
    """`docker context show` needs Docker CLI 23.0; the stub answers it as an
    older CLI does, with an error, and the deploy never asks it."""
    own_state = tmp_path / "stub-state"
    own_state.mkdir()
    stub = subprocess.run(
        [str(STUBS / "docker"), "context", "show"],
        env={"PATH": "/usr/bin:/bin", "STATE": str(own_state)},
        capture_output=True,
        text=True,
    )
    assert stub.returncode != 0 and "not a docker command" in stub.stderr
    done = deploy(CAO_IMAGE_TAG="", STUB_DOCKER_CONTEXT="desktop-linux")
    assert done.returncode == 0, done.stderr
    assert "context show" not in _argv(deploy.state, "docker")


def test_a_remote_daemon_through_docker_host_builds_logs_in_and_pushes(deploy):
    done = deploy(
        CAO_IMAGE_TAG="",
        CAO_ARCH="arm64",
        DOCKER_HOST="ssh://builder@arm-host",
        STUB_DOCKER_CONTEXT="remote-tls",  # not consulted: DOCKER_HOST is set
        STUB_DOCKER_CONTEXT_HOST="tcp://builder:2376",
    )
    assert done.returncode == 0, done.stderr
    docker = _argv(deploy.state, "docker").splitlines()
    assert [ln.split()[0] for ln in docker] == ["build", "login", "push"]
    assert "linux/arm64" in docker[0].split()
    assert set(_docker_hosts(deploy.state).values()) == {"ssh://builder@arm-host"}


def test_a_rebuild_is_kept_only_for_the_same_architecture(deploy):
    assert deploy(CAO_IMAGE_TAG="", CAO_ARCH="arm64").returncode == 0
    arm_tag = (deploy.state / "image").read_text()
    assert deploy(CAO_IMAGE_TAG="", CAO_ARCH="arm64", CAO_IMAGE_REBUILD="1").returncode == 0
    rebuilt = (deploy.state / "image").read_text()
    assert re.fullmatch(rf"{re.escape(arm_tag)}-r[0-9]{{14}}", rebuilt), rebuilt
    # The same architecture keeps the rebuild.
    done = deploy(CAO_IMAGE_TAG="", CAO_ARCH="arm64")
    assert done.returncode == 0, done.stderr
    assert "keeping the rebuilt image" in done.stdout
    assert {i.rsplit(":", 1)[1] for i in _images(deploy.state).values()} == {rebuilt}
    # The other architecture is another image: built, not kept from arm64.
    _fresh_argv(deploy.state)
    done = deploy(CAO_IMAGE_TAG="")
    assert done.returncode == 0, done.stderr
    amd_tag = arm_tag.removesuffix("-arm64") + "-amd64"
    assert {i.rsplit(":", 1)[1] for i in _images(deploy.state).values()} == {amd_tag}
    assert "linux/amd64" in _build_line(deploy.state)


def _cluster_changes(state):
    """kubectl calls that change the cluster (apply, create, delete, patch...)."""
    return [
        ln
        for ln in _argv(state, "kubectl").splitlines()
        if not ln.startswith(("kustomize", "get ", "-n cao-remote get ", "rollout status"))
        and " get " not in f" {ln} "
        and "--dry-run=client" not in ln
    ]


@pytest.mark.parametrize(
    "failure",
    ["STUB_ECR_FAILS", "STUB_DOCKER_BUILD_FAILS", "STUB_DOCKER_PUSH_FAILS"],
)
@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_an_image_failure_changes_nothing_in_the_cluster(deploy, failure, arch):
    done = deploy(CAO_IMAGE_TAG="", CAO_ARCH=arch, **{failure: "1"})
    assert done.returncode == 1, done.stderr
    assert _cluster_changes(deploy.state) == []
    assert not (deploy.state / "applied.yaml").exists()


def test_a_successful_deploy_changes_the_cluster_only_after_the_push(deploy):
    """The ordering the image-failure test relies on, seen from a good run."""
    done = deploy(CAO_IMAGE_TAG="", CAO_ARCH="arm64")
    assert done.returncode == 0, done.stderr
    assert _cluster_changes(deploy.state)  # the helper does see applies
    # The stubs log every call in order: the push precedes the first change.
    calls = (deploy.state / "calls").read_text().splitlines()
    push = next(i for i, ln in enumerate(calls) if ln.startswith("docker push"))
    first_change = next(
        i
        for i, ln in enumerate(calls)
        if ln.startswith("kubectl ")
        and " get " not in ln
        and not ln.startswith("kubectl kustomize")
    )
    assert push < first_change, calls


@needs_kubectl
def test_the_sandboxed_runners_may_reach_only_the_stacks_mount_targets_on_2049():
    policies = {
        d["metadata"]["name"]: d["spec"]
        for d in _render(EKS_SANDBOX)
        if d["kind"] == "NetworkPolicy"
    }
    eks = {d["metadata"]["name"]: d["spec"] for d in _render(EKS) if d["kind"] == "NetworkPolicy"}
    assert set(policies) == set(eks)
    assert {n for n in policies if policies[n] != eks[n]} == {"runner-egress"}
    egress = policies["runner-egress"]["egress"]
    assert egress[:-1] == eks["runner-egress"]["egress"]
    assert egress[-1] == {
        "to": [
            {"ipBlock": {"cidr": "<efs-mount-target-ip-a>/32"}},
            {"ipBlock": {"cidr": "<efs-mount-target-ip-b>/32"}},
        ],
        "ports": [{"port": 2049, "protocol": "TCP"}],
    }
    # The plain EKS runners mount nothing themselves: no NFS rule there.
    assert not [
        r
        for r in eks["runner-egress"]["egress"]
        if {"port": 2049, "protocol": "TCP"} in r.get("ports", [])
    ]


def test_the_stack_outputs_the_mount_target_addresses():
    outputs = _cfn()["Outputs"]
    targets = _resources("AWS::EFS::MountTarget")
    assert len(targets) == 2
    rendered = {outputs[n]["Value"] for n in ("WorkspaceMountTargetIpA", "WorkspaceMountTargetIpB")}
    assert rendered == {f"{name}.IpAddress" for name in targets}


@pytest.mark.parametrize("a,b", [("10.42.10.25", "10.42.11.37"), ("192.168.3.4", "172.16.200.1")])
def test_a_sandbox_deploy_allows_nfs_to_the_stacks_mount_targets(deploy, a, b):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", STUB_MOUNT_IP_A=a, STUB_MOUNT_IP_B=b)
    assert done.returncode == 0, done.stderr
    (policy,) = [
        d
        for d in _applied_docs(deploy.state)
        if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "runner-egress"
    ]
    assert policy["spec"]["egress"][-1] == {
        "to": [
            {"ipBlock": {"cidr": f"{a}/32"}},
            {"ipBlock": {"cidr": f"{b}/32"}},
        ],
        "ports": [{"port": 2049, "protocol": "TCP"}],
    }


def test_a_plain_deploy_does_not_read_the_mount_targets(deploy):
    done = deploy(STUB_MOUNT_IP_A="None")
    assert done.returncode == 0, done.stderr
    assert "WorkspaceMountTargetIp" not in _argv(deploy.state, "aws")


@pytest.mark.parametrize(
    "outputs",
    [
        {"STUB_MOUNT_IP_A": "None"},
        {"STUB_MOUNT_IP_B": "None"},
        {"STUB_MOUNT_IP_A": ""},
        {"STUB_MOUNT_IP_B": "10.42.11"},
        {"STUB_MOUNT_IP_A": "10.42.10.256"},
        {"STUB_MOUNT_IP_A": "10.42.10.25/32"},
        {"STUB_MOUNT_IP_B": "0.0.0.0/0"},
        {"STUB_MOUNT_IP_A": "10.42.10.25 10.42.10.26"},
    ],
)
def test_a_sandbox_deploy_refuses_missing_or_bad_mount_target_addresses(deploy, outputs):
    done = deploy(CAO_EKS_SANDBOX="1", CAO_ARCH="arm64", **outputs)
    assert done.returncode == 1, (outputs, done.stderr)
    assert "WorkspaceMountTargetIp" in done.stderr or "not an IPv4 address" in done.stderr
    assert not (deploy.state / "kubectl.argv").exists()
    assert _docker_work(deploy.state) == []


def _without_docker(deploy, tmp_path):
    """A PATH with the aws and kubectl stubs and every system tool but docker."""
    bin_dir = tmp_path / "bin-no-docker"
    bin_dir.mkdir()
    for name in ("aws", "kubectl"):
        (bin_dir / name).symlink_to(STUBS / name)
    (bin_dir / "openssl").symlink_to(deploy.openssl)
    for system in (Path("/usr/bin"), Path("/bin")):
        for tool in system.iterdir():
            target = bin_dir / tool.name
            if tool.name != "docker" and not target.exists() and not target.is_symlink():
                target.symlink_to(tool)
    assert not (bin_dir / "docker").exists()
    return str(bin_dir)


def test_a_pushed_image_with_a_tcp_context_needs_no_docker_context(deploy):
    (deploy.state / "images").write_text("abc1234\n")
    done = deploy(STUB_DOCKER_CONTEXT="remote-tls", STUB_DOCKER_CONTEXT_HOST="tcp://builder:2376")
    assert done.returncode == 0, done.stderr
    assert "already pushed" in done.stdout
    assert _context_calls(deploy.state) == []
    assert _docker_work(deploy.state) == []
    assert {d["kind"] for d in _applied_docs(deploy.state)} >= {"Deployment", "StatefulSet"}


@pytest.mark.parametrize("sandbox", ["", "1"])
def test_a_pushed_image_deploys_without_docker_installed(deploy, tmp_path, sandbox):
    (deploy.state / "images").write_text("abc1234\n")
    # A pinned tag in a sandbox names its architecture (CAO_ARCH).
    arch = "arm64" if sandbox == "1" else ""
    done = deploy(PATH=_without_docker(deploy, tmp_path), CAO_EKS_SANDBOX=sandbox, CAO_ARCH=arch)
    assert done.returncode == 0, done.stderr
    assert "already pushed" in done.stdout
    assert _argv(deploy.state, "docker") == ""
    assert {d["kind"] for d in _applied_docs(deploy.state)} >= {"Deployment", "StatefulSet"}


def test_without_docker_a_needed_build_fails_before_the_cluster_changes(deploy, tmp_path):
    done = deploy(PATH=_without_docker(deploy, tmp_path))
    assert done.returncode != 0
    assert "docker" in done.stderr
    assert _cluster_changes(deploy.state) == []
