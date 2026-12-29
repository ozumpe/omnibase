# The landing page's read-only door to the run records (OMNI-348).
#
# The Pages workflow (.github/workflows/pages.yml) rebuilds the scoreboard and
# the attempts from every run. It signs in with GitHub's own OIDC token, so no
# AWS key is stored in GitHub. Only a job in this repository's `github-pages`
# environment gets the role, and that environment deploys develop only.
#
# What it may read is exactly what scripts/export_site_data.py reads: two files
# of each run and the scored series. Never the EIA trace or the private
# fixtures (licensed), the model calls, or the secret. It can write nothing.

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "site" {
  name                 = "${var.name_prefix}-site-reader"
  max_session_duration = 3600

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
          # GitHub names the repository, or the repository with its fixed ids
          # (the default for repositories made after 2026-07-15).
          "token.actions.githubusercontent.com:sub" = [
            "repo:ozumpe/omnibase:environment:github-pages",
            "repo:ozumpe@8092845/omnibase@1256787482:environment:github-pages",
          ]
        }
      }
    }]
  })
}

resource "aws_iam_role_policy" "site" {
  name = "${var.name_prefix}-read-run-records"
  role = aws_iam_role.site.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ListRuns"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = aws_s3_bucket.artifacts.arn
        Condition = { StringLike = { "s3:prefix" = ["runs/*", "series/*"] } }
      },
      {
        Sid    = "ReadRunRecords"
        Effect = "Allow"
        Action = "s3:GetObject"
        Resource = [
          "${aws_s3_bucket.artifacts.arn}/runs/*/episodic.jsonl",
          "${aws_s3_bucket.artifacts.arn}/runs/*/loop.log",
          "${aws_s3_bucket.artifacts.arn}/series/episodic_scored.jsonl",
        ]
      },
    ]
  })
}
