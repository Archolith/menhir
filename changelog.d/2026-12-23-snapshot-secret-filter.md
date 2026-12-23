## 2026-12-23 - Fix: `menhir sync` refuses more credential files and secrets inside files (#814)

- `src/menhir/snapshot/policy.py`: the sync now refuses `credentials`, `.git-credentials`, `kubeconfig` and `*.kubeconfig`, `.docker/config.json`, `service-account*.json`, `*.tfvars`, `*.tfstate` (and their backups), `*.ovpn`, renamed SSH private keys such as `id_rsa_work` (public `.pub` keys still go), and every file under `.ssh/`, `.aws/`, `.gnupg/` or `.secrets/`.
- Every file that would be uploaded is also checked for a private key block or an AWS access key id, and refused if it has one. AWS's documented example ids are not flagged. `--allow-path` overrides either refusal for one run, as before.
