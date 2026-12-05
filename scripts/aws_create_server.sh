#!/usr/bin/env bash
#
# Creates the Flyby backend server in YOUR AWS project. Run it on your Mac:
#
#   aws login --profile flyby        (only if your sign-in has expired)
#   bash scripts/aws_create_server.sh
#
# What it makes, all in us-east-2 (Ohio). Each piece is made only if it
# doesn't exist yet, so running it again is safe:
#
#   - Key pair "flyby-key": the private key is saved to ~/.ssh/flyby-key.pem
#     (your Mac's key for SSH; keep it, never share it).
#   - Security group (firewall) "flyby-server":
#       SSH   22  from this Mac's current IP only
#       HTTP  80  from anywhere   (Certbot, and redirects to HTTPS)
#       HTTPS 443 from anywhere   (the API and Cockpit, through nginx)
#     Nothing else is open, including Cockpit's own port 9090.
#   - Server "flyby-server": Ubuntu 24.04 LTS, t3.small (2 vCPU, 2 GB RAM),
#     30 GB encrypted disk, standard CPU credits (no surprise burst charges).
#   - Elastic IP "flyby-server": a permanent address for the DNS records.
#
# Cost: about $21 a month (server ~$15, disk ~$2.40, public IP ~$3.65).

set -euo pipefail

export AWS_PROFILE="${AWS_PROFILE:-flyby}"
REGION=us-east-2
NAME=flyby-server
KEY_NAME=flyby-key
KEY_FILE="$HOME/.ssh/flyby-key.pem"
TYPE="${FLYBY_INSTANCE_TYPE:-t3.small}"
DISK_GB=30
CANONICAL=099720109477   # Ubuntu's publisher on AWS

aws() { command aws --region "$REGION" --output text "$@"; }
step() { printf '\n== %s\n' "$*"; }
umask 077

step "Checking your AWS sign-in ($AWS_PROFILE)"
if ! ACCOUNT=$(aws sts get-caller-identity --query Account 2>/dev/null); then
  echo "You're not signed in. Run:  aws login --profile $AWS_PROFILE" >&2
  exit 1
fi
echo "Project account $ACCOUNT, region $REGION"

step "Key pair"
if aws ec2 describe-key-pairs --key-names "$KEY_NAME" >/dev/null 2>&1; then
  if [ ! -f "$KEY_FILE" ]; then
    echo "The key pair $KEY_NAME exists in AWS, but $KEY_FILE isn't on this Mac." >&2
    echo "AWS only hands out a private key once. Delete the key pair in EC2 → Key pairs and run this again." >&2
    exit 1
  fi
  echo "Using $KEY_NAME ($KEY_FILE)"
else
  if [ -e "$KEY_FILE" ]; then
    echo "$KEY_FILE already exists but isn't an AWS key pair here. Move it aside and run this again." >&2
    exit 1
  fi
  mkdir -p "$HOME/.ssh"
  aws ec2 create-key-pair --key-name "$KEY_NAME" --key-type ed25519 --query KeyMaterial > "$KEY_FILE"
  chmod 400 "$KEY_FILE"
  echo "Created $KEY_NAME; private key saved to $KEY_FILE"
fi

step "Firewall (security group)"
VPC=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId')
if [ "$VPC" = "None" ]; then
  echo "There's no default VPC in $REGION, so there's no network to put the server in." >&2
  exit 1
fi
SG=$(aws ec2 describe-security-groups \
  --filters "Name=group-name,Values=$NAME" "Name=vpc-id,Values=$VPC" \
  --query 'SecurityGroups[0].GroupId')
if [ "$SG" = "None" ]; then
  SG=$(aws ec2 create-security-group --group-name "$NAME" --vpc-id "$VPC" \
    --description "Flyby backend: web from anywhere, SSH from the admin IP only" --query GroupId)
  aws ec2 authorize-security-group-ingress --group-id "$SG" --ip-permissions \
    '[{"IpProtocol":"tcp","FromPort":80,"ToPort":80,"IpRanges":[{"CidrIp":"0.0.0.0/0","Description":"HTTP"}]},
      {"IpProtocol":"tcp","FromPort":443,"ToPort":443,"IpRanges":[{"CidrIp":"0.0.0.0/0","Description":"HTTPS"}]}]' >/dev/null
  echo "Created $SG (HTTP and HTTPS open)"
else
  echo "Using $SG"
fi
MY_IP=$(curl -fsS --max-time 10 https://checkip.amazonaws.com | tr -d '[:space:]')
SSH_FROM=$(aws ec2 describe-security-groups --group-ids "$SG" \
  --query 'SecurityGroups[0].IpPermissions[?FromPort==`22`].IpRanges[].CidrIp')
if grep -qwF "$MY_IP/32" <<<"$SSH_FROM"; then
  echo "SSH already allowed from this Mac ($MY_IP)"
else
  aws ec2 authorize-security-group-ingress --group-id "$SG" --ip-permissions \
    "[{\"IpProtocol\":\"tcp\",\"FromPort\":22,\"ToPort\":22,\"IpRanges\":[{\"CidrIp\":\"$MY_IP/32\",\"Description\":\"SSH from admin Mac\"}]}]" >/dev/null
  echo "SSH allowed from this Mac ($MY_IP)"
fi

step "Server"
ID=$(aws ec2 describe-instances \
  --filters "Name=tag:Name,Values=$NAME" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
  --query 'Reservations[0].Instances[0].InstanceId')
if [ "$ID" = "None" ]; then
  AMI=$(aws ec2 describe-images --owners "$CANONICAL" \
    --filters 'Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*' 'Name=state,Values=available' \
    --query 'sort_by(Images,&CreationDate)[-1].ImageId')
  [ "$AMI" != "None" ] || { echo "Couldn't find the Ubuntu 24.04 image." >&2; exit 1; }
  echo "Ubuntu 24.04 image: $AMI"
  ID=$(aws ec2 run-instances --image-id "$AMI" --instance-type "$TYPE" --key-name "$KEY_NAME" \
    --security-group-ids "$SG" \
    --credit-specification CpuCredits=standard \
    --metadata-options HttpTokens=required,HttpEndpoint=enabled,HttpPutResponseHopLimit=2 \
    --block-device-mappings "[{\"DeviceName\":\"/dev/sda1\",\"Ebs\":{\"VolumeSize\":$DISK_GB,\"VolumeType\":\"gp3\",\"Encrypted\":true,\"DeleteOnTermination\":true}}]" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME}]" "ResourceType=volume,Tags=[{Key=Name,Value=$NAME}]" \
    --query 'Instances[0].InstanceId')
  echo "Launched $ID ($TYPE)"
else
  echo "Using $ID"
fi
aws ec2 start-instances --instance-ids "$ID" >/dev/null 2>&1 || true
echo "Waiting for it to be running…"
aws ec2 wait instance-running --instance-ids "$ID"

step "Permanent address (Elastic IP)"
ALLOC=$(aws ec2 describe-addresses --filters "Name=tag:Name,Values=$NAME" --query 'Addresses[0].AllocationId')
if [ "$ALLOC" = "None" ]; then
  ALLOC=$(aws ec2 allocate-address --domain vpc \
    --tag-specifications "ResourceType=elastic-ip,Tags=[{Key=Name,Value=$NAME}]" --query AllocationId)
fi
aws ec2 associate-address --allocation-id "$ALLOC" --instance-id "$ID" --allow-reassociation >/dev/null
IP=$(aws ec2 describe-addresses --allocation-ids "$ALLOC" --query 'Addresses[0].PublicIp')

cat <<EOF

== Done
Server:      $ID ($TYPE, Ubuntu 24.04, $REGION)
Address:     $IP
SSH (Mac):   ssh -i $KEY_FILE ubuntu@$IP

Next: DNS. Two A records for flybyai.net, both pointing at $IP:
  api      → $IP
  cockpit  → $IP
EOF
