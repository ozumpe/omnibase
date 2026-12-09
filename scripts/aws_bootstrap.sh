#!/usr/bin/env bash
# One-time bootstrap for the OMNI-29 run box (docs/AWS_RUN.md).
#
# Invoked as root by the instance's user_data after it clones the repo to
# /home/ubuntu/omnibase; everything user-level runs as ubuntu. Logged by
# user_data to /var/log/sis-bootstrap.log. Idempotent enough to re-run by hand
# if a step fails partway.
set -euo pipefail

REPO_DIR=/home/ubuntu/omnibase

# The exact code this box runs, first line of the log (OMNI-63). `describe`
# says v0.2.0 for a release tag; `|| echo` because the rehearsal copies a
# working tree that may carry no .git.
echo "sis code: $(git -C "$REPO_DIR" describe --tags --always --dirty 2>/dev/null || echo unknown)" \
     "@ $(git -C "$REPO_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"

# --- system layer (root) --------------------------------------------------
# The lock timeout matters at boot: unattended-upgrades runs on the apt-daily
# timer at exactly the moment user_data does, and without waiting for the lock
# `set -e` aborts the bootstrap partway (see the same option in main.tf).
APT_WAIT="-o DPkg::Lock::Timeout=600"
apt-get $APT_WAIT update
# tmux: the loop runs in a session that outlives the SSM session it was started
# from (docs/AWS_RUN.md step 5, OMNI-139). It is not part of the AMI.
# gnupg: the AWS CLI's signature check; python3-venv: uv's pinned install (OMNI-266).
DEBIAN_FRONTEND=noninteractive apt-get $APT_WAIT install -y docker.io git curl jq unzip tmux \
    gnupg python3-venv
systemctl enable --now docker
usermod -aG docker ubuntu

# AWS CLI v2: not preinstalled on Ubuntu AMIs, needed for the secret fetch and
# the artifacts sync (docs/AWS_RUN.md "The run itself"). Installed only with a
# good signature from AWS's CLI key (OMNI-266): the key is committed
# (scripts/aws_cli_key.asc, from the AWS CLI install guide) and its fingerprint
# pinned here. The key expires 2027-07-01; refresh both from the guide before.
AWS_CLI_KEY_FPR=FB5DB77FD5C118B80511ADA8A6310ACC4672475C
if ! command -v aws >/dev/null; then
    GNUPGHOME=$(mktemp -d)
    export GNUPGHOME
    key="$REPO_DIR/scripts/aws_cli_key.asc"
    fpr=$(gpg --batch --show-keys --with-colons "$key" | awk -F: '/^fpr/ {print $10; exit}')
    if [ "$fpr" != "$AWS_CLI_KEY_FPR" ]; then
        echo "the committed AWS CLI key is $fpr, not $AWS_CLI_KEY_FPR: refusing" >&2
        exit 1
    fi
    gpg --batch --dearmor < "$key" > "$GNUPGHOME/awscli.gpg"
    # `uname -m` is x86_64 or aarch64 — exactly AWS's two filenames, so this
    # also works on Graviton (and in an arm64 rehearsal of this script).
    url="https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip"
    curl -sSfL "$url" -o /tmp/awscliv2.zip
    curl -sSfL "$url.sig" -o /tmp/awscliv2.zip.sig
    gpgv --keyring "$GNUPGHOME/awscli.gpg" /tmp/awscliv2.zip.sig /tmp/awscliv2.zip
    unzip -q /tmp/awscliv2.zip -d /tmp
    /tmp/aws/install
    rm -rf /tmp/aws /tmp/awscliv2.zip /tmp/awscliv2.zip.sig "$GNUPGHOME"
    unset GNUPGHOME
fi

# uv, pinned and hash-checked (OMNI-266): pip refuses any wheel whose sha256 is
# not in scripts/uv-requirements.txt. Its own venv, so the system Python is
# left alone; only the uv binaries are put on the PATH.
if [ ! -x /opt/uv/bin/uv ]; then
    python3 -m venv /opt/uv
    /opt/uv/bin/pip install --quiet --require-hashes --only-binary :all: --no-deps \
        -r "$REPO_DIR/scripts/uv-requirements.txt"
fi
ln -sf /opt/uv/bin/uv /usr/local/bin/uv
ln -sf /opt/uv/bin/uvx /usr/local/bin/uvx

# --- user layer (ubuntu) --------------------------------------------------
# Python 3.14 via uv: 24.04's apt does not carry 3.14, and the standard CPython
# build is required — NOT free-threaded; Ray ships no cp314t wheels (CLAUDE.md).
sudo -u ubuntu -H bash -s <<'AS_UBUNTU'
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"   # where `uv tool install` puts poetry
uv python install 3.14
uv tool install poetry
cd "$HOME/omnibase"
poetry env use "$(uv python find 3.14)"
# ui: the runbook starts the operator console on this box (sis.frontend needs
# panel); without it that step dies with ModuleNotFoundError.
poetry install --with real --with llm --with ui
AS_UBUNTU

# The kernel-enforced sandbox image. A real (non-stub) proposer REQUIRES
# SIS_SANDBOX=docker (M1) — and on EC2 the sandbox's --network none is also
# what keeps candidate code away from the IMDS credential endpoint.
sudo -u ubuntu docker build -t sis-gauntlet:latest \
    -f "$REPO_DIR/Dockerfile.gauntlet" "$REPO_DIR"

echo "sis bootstrap complete"
