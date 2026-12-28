# --------------------------------------------------------------------------
# The key that signs a fixture re-draft, and the one role that may use it
# (OMNI-215). About $1 a month. The public half goes into specs/fixture_signer.pem
# by a human's hand (output fixture_signer_public_key): until it is there, no
# attestation is accepted.
#
# The box's role has no kms permission, and the key's own policy refuses every
# signer but the attester role, whatever another policy in the account says.
# --------------------------------------------------------------------------

resource "aws_kms_key" "fixture_signer" {
  description              = "Signs re-drafts of approved fixtures (OMNI-215)"
  key_usage                = "SIGN_VERIFY"
  customer_master_key_spec = "ECC_NIST_P256"
  deletion_window_in_days  = 30

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TheAccountManagesTheKey"
        Effect    = "Allow"
        Principal = { AWS = "arn:aws:iam::${local.account}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        Sid       = "OnlyTheAttesterSigns"
        Effect    = "Deny"
        Principal = { AWS = "*" }
        Action    = "kms:Sign"
        Resource  = "*"
        Condition = { ArnNotEquals = { "aws:PrincipalArn" = aws_iam_role.attester.arn } }
      },
    ]
  })
}

data "aws_kms_public_key" "fixture_signer" {
  key_id = aws_kms_key.fixture_signer.arn
}

resource "aws_iam_role" "attester" {
  name        = "${var.name_prefix}-attester"
  description = "Signs a fixture re-draft; assumed only by the attest-fixture document (OMNI-215)"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ssm.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account }
        ArnLike      = { "aws:SourceArn" = "arn:aws:ssm:${var.region}:${local.account}:automation-execution/*" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "attester" {
  name = "${var.name_prefix}-attest-a-redraft"
  role = aws_iam_role.attester.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "SeeTheBoxAndWhatItWasTold"
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances", "ssm:ListCommands", "ssm:ListCommandInvocations",
          "ssm:GetCommandInvocation"
        ]
        Resource = "*"
      },
      {
        Sid      = "StepsOnlyOnAScheduledRunsBox"
        Effect   = "Allow"
        Action   = "ssm:SendCommand"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = {
          "ssm:resourceTag/Name"           = var.name_prefix
          "ssm:resourceTag/sis:created-by" = "scheduled-run"
        } }
      },
      {
        Sid      = "OnlyTheBoxStepDocument"
        Effect   = "Allow"
        Action   = "ssm:SendCommand"
        Resource = aws_ssm_document.box_step.arn
      },
      {
        Sid       = "SignWithTheOneKey"
        Effect    = "Allow"
        Action    = "kms:Sign"
        Resource  = aws_kms_key.fixture_signer.arn
        Condition = { StringEquals = { "kms:SigningAlgorithm" = "ECDSA_SHA_256" } }
      },
    ]
  })
}
