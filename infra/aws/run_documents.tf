# --------------------------------------------------------------------------
# What the scheduled run's keys may do (OMNI-249, L57). They hold neither a
# shell on the box nor ec2:RunInstances with the box's role, since either one
# reads the run's secret. They may start three documents, all fixed here:
#
#   <prefix>-launch-box  launches the one box, as the launcher role below, from
#                        a release tag of the repository (launch_box.py);
#   <prefix>-box-step    runs one named step of the box's own copy of
#                        scripts/aws_scheduled_run.py (box_step.sh);
#   <prefix>-attest-fixture  has the box re-draft an approved fixture before its
#                        loop starts and signs what it drafted, as the attester
#                        role below (attest_fixture.py, OMNI-215).
#
# The keys can change none of them. The policy that limits them to these is
# scheduled_runner_policy.template.json.
# --------------------------------------------------------------------------

locals {
  account  = data.aws_caller_identity.current.account_id
  ec2_arn  = "arn:aws:ec2:${var.region}:${local.account}"
  run_id   = "^[0-9]{8}T[0-9]{6}Z$"
  box_tags = { "aws:RequestTag/Name" = var.name_prefix, "aws:RequestTag/sis:created-by" = "scheduled-run" }
}

resource "aws_iam_role" "launcher" {
  name        = "${var.name_prefix}-launcher"
  description = "Launches the scheduled run's box; assumed only by the launch-box document (OMNI-249)"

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

resource "aws_iam_role_policy" "launcher" {
  name = "${var.name_prefix}-launch-one-box"
  role = aws_iam_role.launcher.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "SeeWhatIsThere"
        Effect   = "Allow"
        Action   = ["ec2:DescribeInstances", "ec2:DescribeImages"]
        Resource = "*"
      },
      {
        Sid      = "FindTheUbuntuAMI"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${var.region}::parameter/aws/service/canonical/*"
      },
      {
        Sid      = "LaunchOnlyTheTaggedRunBox"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = {
          StringEquals = merge(local.box_tags, {
            "ec2:InstanceType"       = var.instance_type
            "ec2:MetadataHttpTokens" = "required"
          })
        }
      },
      {
        # One size and type of disk, encrypted (OMNI-172's leftover).
        Sid      = "LaunchOnlyWithTheBoxDisk"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.ec2_arn}:volume/*"
        Condition = {
          NumericLessThanEquals = { "ec2:VolumeSize" = tostring(var.root_volume_gb) }
          StringEquals          = { "ec2:VolumeType" = "gp3" }
          Bool                  = { "ec2:Encrypted" = "true" }
        }
      },
      {
        # Canonical's AMIs carry the owner alias `amazon`, which is what
        # ec2:Owner sees (docs/AWS_RUN.md).
        Sid       = "LaunchFromCanonicalUbuntuOnly"
        Effect    = "Allow"
        Action    = "ec2:RunInstances"
        Resource  = "arn:aws:ec2:${var.region}::image/*"
        Condition = { StringEquals = { "ec2:Owner" = ["099720109477", "amazon"] } }
      },
      {
        Sid      = "LaunchIntoTheEgressOnlyGroup"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = aws_security_group.egress_only.arn
      },
      {
        Sid      = "LaunchSideResources"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = ["${local.ec2_arn}:subnet/*", "${local.ec2_arn}:network-interface/*"]
      },
      {
        Sid       = "TagOnlyAtLaunch"
        Effect    = "Allow"
        Action    = "ec2:CreateTags"
        Resource  = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        # Its own box again, when it finds it launched a second one.
        Sid      = "TakeBackASecondBox"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = {
          "aws:ResourceTag/Name"           = var.name_prefix
          "aws:ResourceTag/sis:created-by" = "scheduled-run"
        } }
      },
      {
        Sid       = "GiveTheBoxItsRole"
        Effect    = "Allow"
        Action    = "iam:PassRole"
        Resource  = aws_iam_role.instance.arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      },
    ]
  })
}

# A changed document is replaced, never updated in place: SSM keeps an updated
# document's old versions, and a caller could go on asking for the one without
# the fix. IAM can't stop that for ssm:SendCommand, which has no condition for
# the version. So the only version there is, is this one.
resource "terraform_data" "launch_box" {
  input = sha256(local.launch_box)
}

resource "terraform_data" "box_step" {
  input = sha256(local.box_step)
}

resource "terraform_data" "attest_fixture" {
  input = sha256(local.attest_fixture)
}

resource "aws_ssm_document" "launch_box" {
  name            = "${var.name_prefix}-launch-box"
  document_type   = "Automation"
  document_format = "JSON"
  content         = local.launch_box

  lifecycle {
    replace_triggered_by = [terraform_data.launch_box]
  }
}

resource "aws_ssm_document" "box_step" {
  name            = "${var.name_prefix}-box-step"
  document_type   = "Command"
  document_format = "JSON"
  target_type     = "/AWS::EC2::Instance"
  content         = local.box_step

  lifecycle {
    replace_triggered_by = [terraform_data.box_step]
  }
}

resource "aws_ssm_document" "attest_fixture" {
  name            = "${var.name_prefix}-attest-fixture"
  document_type   = "Automation"
  document_format = "JSON"
  content         = local.attest_fixture

  lifecycle {
    replace_triggered_by = [terraform_data.attest_fixture]
  }
}

locals {
  launch_box = jsonencode({
    schemaVersion = "0.3"
    description   = "Launch the scheduled run's one box from a release tag (OMNI-249)."
    # Fixed, not a parameter: the caller picks no role.
    assumeRole = aws_iam_role.launcher.arn
    parameters = {
      RepoRef = {
        type           = "String"
        description    = "The release tag the box clones"
        allowedPattern = "^v[0-9]+\\.[0-9]+\\.[0-9]+$"
      }
      RunId = {
        type           = "String"
        description    = "The run, as a tag on the box"
        allowedPattern = local.run_id
      }
    }
    mainSteps = [{
      name           = "launch"
      action         = "aws:executeScript"
      timeoutSeconds = 300
      onFailure      = "Abort"
      isEnd          = true
      inputs = {
        Runtime = "python3.12"
        Handler = "launch"
        Script  = file("${path.module}/launch_box.py")
        InputPayload = {
          RepoRef         = "{{ RepoRef }}"
          MinRef          = var.repo_ref # no release older than the one this stack came from
          ExecutionId     = "{{ automation:EXECUTION_ID }}"
          RunId           = "{{ RunId }}"
          Name            = var.name_prefix
          InstanceType    = var.instance_type
          VolumeGb        = tostring(var.root_volume_gb)
          SecurityGroupId = aws_security_group.egress_only.id
          InstanceProfile = aws_iam_instance_profile.instance.name
          UserData = templatefile("${path.module}/modules/box/user_data.sh.tftpl", {
            repo_ref         = "@REPO_REF@" # launch_box.py puts the checked tag here
            repo_url         = var.repo_url
            alerts_topic_arn = aws_sns_topic.alerts.arn
            artifacts_bucket = aws_s3_bucket.artifacts.bucket
          })
        }
      }
      outputs = [{ Name = "InstanceId", Selector = "$.Payload.InstanceId", Type = "String" }]
    }]
    outputs = ["launch.InstanceId"]
  })

  attest_fixture = jsonencode({
    schemaVersion = "0.3"
    description   = "Have the scheduled run's box re-draft an approved fixture, and sign it (OMNI-215)."
    # Fixed, not a parameter: the caller picks no role.
    assumeRole = aws_iam_role.attester.arn
    parameters = {
      Fixture = {
        type           = "String"
        description    = "The approved private fixture to re-draft"
        allowedPattern = "^[a-z_][a-z0-9_]{0,63}$"
      }
      RunId = {
        type           = "String"
        description    = "The run whose box drafts it"
        allowedPattern = local.run_id
      }
    }
    mainSteps = [{
      name           = "attest"
      action         = "aws:executeScript"
      timeoutSeconds = 420
      onFailure      = "Abort"
      isEnd          = true
      inputs = {
        Runtime = "python3.12"
        Handler = "attest"
        Script  = file("${path.module}/attest_fixture.py")
        InputPayload = {
          Fixture      = "{{ Fixture }}"
          RunId        = "{{ RunId }}"
          Name         = var.name_prefix
          StepDocument = aws_ssm_document.box_step.name
          KeyId        = aws_kms_key.fixture_signer.arn
        }
      }
      outputs = [
        { Name = "Outcome", Selector = "$.Payload.Outcome", Type = "String" },
        { Name = "Attestation", Selector = "$.Payload.Attestation", Type = "String" },
      ]
    }]
    outputs = ["attest.Outcome", "attest.Attestation"]
  })

  box_step = jsonencode({
    schemaVersion = "2.2"
    description   = "One named step of a scheduled run on its box (OMNI-249)."
    parameters = {
      Step = {
        type          = "String"
        description   = "Which step"
        allowedValues = ["boot", "start", "tail", "interrupt", "redraft"]
      }
      RunId = {
        type           = "String"
        description    = "The run"
        default        = "00000000T000000Z"
        allowedPattern = local.run_id
      }
      Options = {
        # Flags for the box's own argument parser, which knows and bounds each
        # one. The charset is what keeps them from being shell.
        type           = "String"
        description    = "start, redraft: --flag=value pairs, separated by single spaces"
        default        = ""
        allowedPattern = "^(--[a-z][a-z-]*(=[A-Za-z0-9._:/@-]+)?( --[a-z][a-z-]*(=[A-Za-z0-9._:/@-]+)?)*)?$"
        maxChars       = 1000
      }
    }
    mainSteps = [{
      name   = "step"
      action = "aws:runShellScript"
      inputs = {
        timeoutSeconds = "300"
        runCommand     = split("\n", trimspace(file("${path.module}/box_step.sh")))
      }
    }]
  })
}
