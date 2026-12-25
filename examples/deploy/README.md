# Deploy

Run CAO somewhere other than one laptop.

| Example | Shows | Needs |
|---------|-------|-------|
| [`ec2/`](ec2/README.md) | CAO on one always-on EC2 box, reached from your laptop | AWS account |
| [`eks/`](eks/README.md) | A supervisor with elastic workers on Kubernetes (EKS) | AWS account, EKS |
| [`remote-runners/`](remote-runners/README.md) | [EXPERIMENTAL] One `cao-server` placing terminals on execution-only `cao-runner` pods (kind or EKS) | Kubernetes (kind, or EKS on AWS) |
| [`fleet/`](fleet/README.md) | One coordinator driving CAO nodes on many machines | Two or more machines |
| [`decision-model-host/`](decision-model-host/README.md) | An open-weight decision model, run locally or on AWS | Your machine or an AWS account |

Next: [`showcases/`](../showcases/README.md) has large end-to-end demos.
