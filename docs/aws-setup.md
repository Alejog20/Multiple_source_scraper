# AWS setup — exact CLI commands to run

This is a step-by-step runbook using the `aws` CLI directly, not the Console
— every resource this creates is a single, readable command instead of a
sequence of console clicks you can't diff or re-check later. Nothing here
is applied automatically as one script (no Terraform/CloudFormation,
deliberately — provisioning account-level IAM resources isn't something to
run unattended). Run each block yourself, in order; later steps depend on
earlier ones, and several commands save a value into a shell variable that
a later block reads.

If a command errors with something like "role does not exist" or
"profile not found" immediately after you created it, wait ~10 seconds and
re-run it — IAM changes take a few seconds to propagate.

## 0. Prerequisites

Install the AWS CLI v2 and the Session Manager plugin (lets you get an
interactive shell on the instance without SSH):

```bash
# macOS
brew install awscli
brew install --cask session-manager-plugin
```

Configure your credentials (an IAM user or SSO profile with admin-ish
permissions is fine for this one-time setup — the *roles* you create below
are what the running bot and GitHub Actions actually use day to day):

```bash
aws configure
# AWS Access Key ID: <paste it>
# AWS Secret Access Key: <paste it>
# Default region name: us-east-1
# Default output format: json
```

Save your account ID and region into shell variables — every command below
reuses these:

```bash
export AWS_REGION=us-east-1   # must match .github/workflows/deploy-ec2.yml
export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
echo "Account: $ACCOUNT_ID   Region: $AWS_REGION"
```

Make a scratch folder for the JSON policy files this guide writes:

```bash
mkdir -p ~/scraper-bot-aws && cd ~/scraper-bot-aws
```

(These exported variables only live in your current terminal. If you open
a new tab, re-run the `export` lines above before continuing.)

## 1. S3 bucket for DB backups

Needs to exist before step 2, since the instance role's permissions
reference it by name.

```bash
export BACKUP_BUCKET="scraper-bot-backups-${ACCOUNT_ID}"

aws s3api create-bucket \
  --bucket "$BACKUP_BUCKET" \
  --region "$AWS_REGION"

aws s3api put-bucket-encryption \
  --bucket "$BACKUP_BUCKET" \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

aws s3api put-public-access-block \
  --bucket "$BACKUP_BUCKET" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

cat > lifecycle.json <<'EOF'
{
  "Rules": [
    {
      "ID": "expire-scraper-backups-after-30-days",
      "Filter": { "Prefix": "scraper/" },
      "Status": "Enabled",
      "Expiration": { "Days": 30 }
    }
  ]
}
EOF

aws s3api put-bucket-lifecycle-configuration \
  --bucket "$BACKUP_BUCKET" \
  --lifecycle-configuration file://lifecycle.json

echo "Backup bucket: $BACKUP_BUCKET"
```

## 2. IAM role for the EC2 instance

This is the identity the *bot itself* assumes at runtime — it's what lets
SSM Agent on the box receive deploy commands, and what lets the daily
backup script write to S3. It is **not** the same role as the GitHub
Actions deploy role in step 5.

```bash
cat > ec2-trust-policy.json <<'EOF'
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": { "Service": "ec2.amazonaws.com" },
      "Action": "sts:AssumeRole"
    }
  ]
}
EOF

aws iam create-role \
  --role-name scraper-bot-ec2-role \
  --assume-role-policy-document file://ec2-trust-policy.json

aws iam attach-role-policy \
  --role-name scraper-bot-ec2-role \
  --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore

cat > ec2-backup-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::${BACKUP_BUCKET}/scraper/*"
    }
  ]
}
EOF

aws iam put-role-policy \
  --role-name scraper-bot-ec2-role \
  --policy-name scraper-bot-s3-backup \
  --policy-document file://ec2-backup-policy.json

aws iam create-instance-profile --instance-profile-name scraper-bot-ec2-profile

aws iam add-role-to-instance-profile \
  --instance-profile-name scraper-bot-ec2-profile \
  --role-name scraper-bot-ec2-role
```

## 3. Security group — no inbound rules at all

The bot only makes outbound connections (Telegram, Amazon, MercadoLibre);
deploys go through SSM, not SSH. So this security group needs **zero**
inbound rules — the default outbound-allow-all AWS creates automatically
is all it needs.

```bash
export VPC_ID=$(aws ec2 describe-vpcs \
  --filters Name=isDefault,Values=true \
  --query 'Vpcs[0].VpcId' --output text)

export SG_ID=$(aws ec2 create-security-group \
  --group-name scraper-bot-sg \
  --description "Scraper bot - no inbound, SSM-only access" \
  --vpc-id "$VPC_ID" \
  --query 'GroupId' --output text)

echo "Security group: $SG_ID (no inbound rules added — that's correct)"
```

## 4. Launch the EC2 instance

`t4g.small` is ARM64 (Graviton) — cheaper than the equivalent x86 instance,
and the project's `Dockerfile` already builds for `linux/arm64`. This
grabs the latest Ubuntu 24.04 ARM64 AMI automatically via AWS's public SSM
parameter, so you don't have to go hunt an AMI ID in the Console:

```bash
export AMI_ID=$(aws ssm get-parameters \
  --names /aws/service/canonical/ubuntu/server/24.04/stable/current/arm64/hvm/ebs-gp3/ami-id \
  --query 'Parameters[0].Value' --output text)

export ROOT_DEVICE=$(aws ec2 describe-images \
  --image-ids "$AMI_ID" \
  --query 'Images[0].RootDeviceName' --output text)

export INSTANCE_ID=$(aws ec2 run-instances \
  --image-id "$AMI_ID" \
  --instance-type t4g.small \
  --security-group-ids "$SG_ID" \
  --iam-instance-profile "Name=scraper-bot-ec2-profile" \
  --metadata-options "HttpTokens=required,HttpEndpoint=enabled" \
  --block-device-mappings "[{\"DeviceName\":\"$ROOT_DEVICE\",\"Ebs\":{\"VolumeSize\":20,\"VolumeType\":\"gp3\",\"Encrypted\":true,\"DeleteOnTermination\":true}}]" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=scraper-bot}]" \
  --query 'Instances[0].InstanceId' --output text)

echo "Instance: $INSTANCE_ID"
```

Notes on what that command is doing, since every flag matters here:

- `--metadata-options "HttpTokens=required"` forces **IMDSv2** (not just
  "available") — this is what `scripts/probe_amazon.py` and `/diag`'s EC2
  detection check for, and it closes the SSRF-to-credential-theft path
  IMDSv1 is known for.
- `Encrypted=true` on the EBS volume — free, no reason not to.
- No `--key-name` — deliberately no SSH key pair. You will never SSH into
  this box.

Wait for it to finish booting and register with SSM (can take 1-2 minutes
for a fresh instance):

```bash
aws ec2 wait instance-running --instance-ids "$INSTANCE_ID"

# Poll until this prints "Online" — SSM Agent needs a moment to check in
aws ssm describe-instance-information \
  --filters "Key=InstanceIds,Values=$INSTANCE_ID" \
  --query 'InstanceInformationList[0].PingStatus' --output text
```

## 5. On-the-instance setup (via SSM Session Manager — no SSH)

This opens an interactive shell on the box itself, through AWS's API, not
through a network port:

```bash
aws ssm start-session --target "$INSTANCE_ID"
```

Everything below this line runs **inside that session**, not on your
laptop — your local `$BACKUP_BUCKET` variable doesn't carry over, so note
its value before you connect:

```bash
echo "Bucket to paste in below: $BACKUP_BUCKET"
```

Inside the SSM session:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-plugin git

# 2GB swap — t4g.small has 2GB RAM and Chromium + the bot process can get
# tight without it
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# Automatic security updates
sudo apt install -y unattended-upgrades

sudo mkdir -p /opt/scraper-bot
sudo chown $USER /opt/scraper-bot
git clone https://github.com/Alejog20/Multiple_source_scraper.git /opt/scraper-bot
cd /opt/scraper-bot
cp .env.example .env
chmod 600 .env
nano .env
# Fill in: TELEGRAM_BOT_TOKEN, ALLOWED_USER_IDS, ADMIN_USER_ID, etc.
# See docs/amazon-access-test.md for HTTPS_PROXY_AMAZON.
# Ctrl+O to save, Ctrl+X to exit nano.

mkdir -p data
sudo chown -R 10001:10001 data   # container runs as UID 10001, not root

sudo docker compose build
sudo docker compose up -d
sudo docker compose logs -f   # Ctrl+C to stop following, bot keeps running
```

When the logs look healthy, exit the session (`exit` or Ctrl+D) and come
back to your laptop's terminal for the rest of this guide.

## 6. IAM role for GitHub Actions (OIDC — no long-lived AWS keys)

This is the separate identity `deploy-ec2.yml` assumes to call
`ssm:SendCommand` — authenticated via GitHub's OIDC token, never a stored
AWS access key.

```bash
# One-time per AWS account — skip this specific command if you've already
# federated GitHub Actions with this account before:
aws iam create-open-id-connect-provider \
  --url https://token.actions.githubusercontent.com \
  --client-id-list sts.amazonaws.com \
  --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1

cat > gha-trust-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::${ACCOUNT_ID}:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com"
        },
        "StringLike": {
          "token.actions.githubusercontent.com:sub": "repo:Alejog20/Multiple_source_scraper:ref:refs/heads/master"
        }
      }
    }
  ]
}
EOF

aws iam create-role \
  --role-name scraper-bot-gha-deploy \
  --assume-role-policy-document file://gha-trust-policy.json

cat > gha-permissions-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["ssm:SendCommand"],
      "Resource": [
        "arn:aws:ec2:${AWS_REGION}:${ACCOUNT_ID}:instance/${INSTANCE_ID}",
        "arn:aws:ssm:${AWS_REGION}::document/AWS-RunShellScript"
      ]
    },
    {
      "Effect": "Allow",
      "Action": ["ssm:GetCommandInvocation"],
      "Resource": "*"
    }
  ]
}
EOF

aws iam put-role-policy \
  --role-name scraper-bot-gha-deploy \
  --policy-name scraper-bot-deploy-permissions \
  --policy-document file://gha-permissions-policy.json

export DEPLOY_ROLE_ARN=$(aws iam get-role \
  --role-name scraper-bot-gha-deploy \
  --query 'Role.Arn' --output text)

echo "Deploy role ARN: $DEPLOY_ROLE_ARN"
```

(`ssm:GetCommandInvocation` can't be scoped to one resource — that's an
AWS limitation on that specific action, not a shortcut taken here.)

## 7. GitHub repo secrets & variables

The repo is already connected via the `gh` CLI, so this is three commands
instead of three trips through Settings → Secrets:

```bash
gh secret set AWS_DEPLOY_ROLE_ARN --body "$DEPLOY_ROLE_ARN"
gh secret set EC2_INSTANCE_ID --body "$INSTANCE_ID"

# Only flip this once step 5 is done and `docker compose up -d` already
# ran successfully once on the box — this variable is what turns the
# deploy-ec2.yml job from "skipped" to "runs".
gh variable set DEPLOY_ENABLED --body "true"
```

From this point on, every `Tests` run that succeeds on `master` triggers
`deploy-ec2.yml`, which SSHes into nothing (literally) and instead runs
`git reset --hard` + `docker compose up -d --build` on the instance via
SSM.

## 8. Daily DB backup to S3

Reconnect to the instance and install a systemd timer that calls
`scripts/backup_db.sh` (already on the box — it came with the `git clone`
in step 5):

```bash
aws ssm start-session --target "$INSTANCE_ID"
```

Inside the session (replace `<BACKUP_BUCKET>` with the value you echoed
back in step 5 — e.g. `scraper-bot-backups-123456789012`):

```bash
sudo tee /etc/systemd/system/scraper-backup.service > /dev/null <<'EOF'
[Unit]
Description=Backup scraper_jobs.db to S3

[Service]
Type=oneshot
Environment=S3_BUCKET=<BACKUP_BUCKET>
Environment=DB_PATH=/opt/scraper-bot/data/scraper_jobs.db
ExecStart=/opt/scraper-bot/scripts/backup_db.sh
EOF

sudo tee /etc/systemd/system/scraper-backup.timer > /dev/null <<'EOF'
[Unit]
Description=Daily scraper_jobs.db backup

[Timer]
OnCalendar=*-*-* 09:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo systemctl enable --now scraper-backup.timer
sudo systemctl start scraper-backup.service   # test it once immediately
sudo systemctl status scraper-backup.service   # should show "success"
```

Exit the session when done.

## 9. Cost control — AWS Budget with email alerts

Run this from your laptop, not the instance. Replace `<YOUR_EMAIL>` with
where you want the alerts sent:

```bash
export BUDGET_EMAIL="<YOUR_EMAIL>"

cat > budget.json <<EOF
{
  "BudgetName": "scraper-bot-monthly",
  "BudgetLimit": { "Amount": "10", "Unit": "USD" },
  "BudgetType": "COST",
  "TimeUnit": "MONTHLY"
}
EOF

cat > budget-notifications.json <<EOF
[
  {
    "Notification": {
      "NotificationType": "ACTUAL",
      "ComparisonOperator": "GREATER_THAN",
      "Threshold": 50,
      "ThresholdType": "PERCENTAGE"
    },
    "Subscribers": [{ "SubscriptionType": "EMAIL", "Address": "${BUDGET_EMAIL}" }]
  },
  {
    "Notification": {
      "NotificationType": "ACTUAL",
      "ComparisonOperator": "GREATER_THAN",
      "Threshold": 100,
      "ThresholdType": "PERCENTAGE"
    },
    "Subscribers": [{ "SubscriptionType": "EMAIL", "Address": "${BUDGET_EMAIL}" }]
  }
]
EOF

aws budgets create-budget \
  --account-id "$ACCOUNT_ID" \
  --budget file://budget.json \
  --notifications-with-subscribers file://budget-notifications.json
```

A `t4g.small` running 24/7 plus a 20GB gp3 volume and S3 backups should sit
well under $10/mo, so either alert firing (50% = $5, 100% = $10) means
something unexpected is running — a leaked EBS snapshot, a forgotten
Elastic IP, etc.

## 10. Optional: SSM Parameter Store for the bot token

Instead of a plaintext `.env` on disk, store `TELEGRAM_BOT_TOKEN` as a
`SecureString` and fetch it at deploy time instead:

```bash
aws ssm put-parameter \
  --name /scraper-bot/telegram-token \
  --type SecureString \
  --value "<your-telegram-bot-token>" \
  --region "$AWS_REGION"
```

Then extend the SSM Run Command script in `deploy-ec2.yml` (or a wrapper
script on the instance) to run:

```bash
aws ssm get-parameter --name /scraper-bot/telegram-token --with-decryption \
  --query Parameter.Value --output text
```

and write it into `.env` before `docker compose up -d`. This is optional —
a `chmod 600 .env` file on a box with no inbound access and no SSH is
already a reasonable bar; only do this if you want the token to never
touch disk in plaintext at all.

## Quick reference — what you just created

| Resource | Name/ID |
|---|---|
| S3 backup bucket | `$BACKUP_BUCKET` |
| EC2 instance role | `scraper-bot-ec2-role` |
| Instance profile | `scraper-bot-ec2-profile` |
| Security group | `$SG_ID` |
| EC2 instance | `$INSTANCE_ID` |
| GitHub OIDC deploy role | `scraper-bot-gha-deploy` (`$DEPLOY_ROLE_ARN`) |

If you ever need to tear this down: `aws ec2 terminate-instances
--instance-ids $INSTANCE_ID`, then detach/delete the role, instance
profile, security group, and OIDC-trusting role in roughly reverse order.
