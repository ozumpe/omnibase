# infra/aws

Terraform config for the OMNI-29 one-node run. **Read `docs/AWS_RUN.md` first**
— it is the design note and the runbook; this directory is only its
implementation.

**Driven with [OpenTofu](https://opentofu.org) (`tofu`), not HashiCorp
Terraform.** Same HCL, same `hashicorp/aws` provider, same state format — the
difference is the licence: Terraform moved to BSL-1.1 at v1.6, OpenTofu is the
MPL-2.0 fork. This project already picked Ray over Akka to stay clear of BSL
(`DESIGN.md` §2), so applying that stance to its own infra tooling costs
nothing and keeps the repo's licensing story consistent. `terraform` still
works on these files if you prefer it; the committed `.terraform.lock.hcl`
records provider hashes from OpenTofu's registry, so it would rewrite that one
file back.

```bash
tofu init
echo 'alert_email = "you@example.com"' > terraform.tfvars   # gitignored
tofu plan
tofu apply
```

State is local and gitignored, like `terraform.tfvars`.

**The landing page's reader** (OMNI-348). `site.tf` makes a role that only this
repository's `github-pages` environment can take, with no stored key. It reads
each run's `episodic.jsonl` and `loop.log` and the scored series, nothing else.
It is its own apply, after the scheduled run's documents (OMNI-249,
`docs/AWS_RUN.md`) are in place and a watched run has passed. From the repository
root, on an up-to-date `develop`, with `create_instance` as you last applied it:

```bash
tofu -chdir=infra/aws init
tofu -chdir=infra/aws plan -var create_instance=false -out=base.tfplan
```

Expect 3 to add (GitHub's identity provider, a role and its policy), nothing
destroyed, and neither run document replaced. If the plan says otherwise, stop.
(If your AWS account already has a `token.actions.githubusercontent.com` OIDC
provider, import it first with `tofu -chdir=infra/aws import
aws_iam_openid_connect_provider.github
arn:aws:iam::<account>:oidc-provider/token.actions.githubusercontent.com`.)
Then apply it and tell GitHub the role's name once; until then the page shows the
committed `site/data/site.json`:

```bash
tofu -chdir=infra/aws apply base.tfplan
gh secret set SITE_ROLE_ARN --repo ozumpe/omnibase --body "$(tofu -chdir=infra/aws output -raw site_role_arn)"
gh workflow run pages.yml --repo ozumpe/omnibase
```

**Who builds the box** (OMNI-169). The instance is `modules/box`. This stack
builds it while `create_instance` is true, the default and the human runbook.
A scheduled run (`scripts/aws_scheduled_run.py --box ephemeral`) has it built by
this stack's `launch-box` document and drives it through `box-step`
(`run_documents.tf`, OMNI-249), under keys limited to the runner policy (`scheduled_runner_policy.template.json`,
filled in for your account by `scripts/runner_policy.py`). Set
`create_instance = false` here before scheduling runs, so this stack keeps only
the base (secret, pager, bucket, role, group, budget) and two boxes never share
a Name tag. See `docs/AWS_RUN.md` "Scheduled runs". The Secrets Manager
secret is created empty on purpose: put the value in with
`scripts/aws_secret.py --upload` (see the `put_secret_hint` output), never
through the config, so it never enters state. The whole run-day sequence is at
the top of `docs/AWS_RUN.md`; `scripts/rehearse_aws_run.sh` rehearses the box
locally without AWS.
