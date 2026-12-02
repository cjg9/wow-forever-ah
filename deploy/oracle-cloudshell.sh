#!/usr/bin/env bash
# Creates the Always Free VM for the WoW Forever AH service and installs it, all from
# Oracle Cloud Shell (the >_ icon at the top right of the Oracle console). In Cloud Shell:
#   1. Menu (gear or ☰ in the Cloud Shell bar) > Upload > pick this file
#   2. bash oracle-cloudshell.sh
# It creates: a network (fah-vcn) with SSH and web (port 80) open, an Ubuntu VM named
# "fah" (Ampere A1, 1 OCPU / 6 GB, or E2.1.Micro if Ampere is out of capacity), all
# inside the Always Free limits. Then it asks you to add a read-only deploy key to the
# GitHub repo, and installs the service on the VM, where you type the Blizzard keys.
# Safe to run again: it reuses what already exists.
set -euo pipefail

REPO=cjg9/wow-forever-ah
NAME=fah
C=${OCI_TENANCY:-}
if [ -z "$C" ]; then
  C=$(oci iam compartment list --include-root --access-level ACCESSIBLE --compartment-id-in-subtree true \
        --query "data[?starts_with(id, 'ocid1.tenancy')].id | [0]" --raw-output)
fi
[ -n "$C" ] || { echo "Run this in Oracle Cloud Shell." >&2; exit 1; }

first() { "$@" 2>/dev/null | grep -v '^Query returned empty' | head -1 || true; }
say() { printf '\n== %s\n' "$*"; }

say "SSH keys (kept in your Cloud Shell home)"
mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/fah ] || ssh-keygen -q -t ed25519 -N "" -C fah-admin -f ~/.ssh/fah
[ -f ~/.ssh/fah_github ] || ssh-keygen -q -t ed25519 -N "" -C fah-vm-read-only -f ~/.ssh/fah_github

say "Network"
VCN=$(first oci network vcn list -c "$C" --display-name fah-vcn --lifecycle-state AVAILABLE --query 'data[0].id' --raw-output)
if [ -z "$VCN" ]; then
  VCN=$(oci network vcn create -c "$C" --cidr-blocks '["10.0.0.0/16"]' --display-name fah-vcn \
          --dns-label fahvcn --wait-for-state AVAILABLE --query data.id --raw-output)
fi
RT=$(oci network vcn get --vcn-id "$VCN" --query 'data."default-route-table-id"' --raw-output)
SL=$(oci network vcn get --vcn-id "$VCN" --query 'data."default-security-list-id"' --raw-output)
IGW=$(first oci network internet-gateway list -c "$C" --vcn-id "$VCN" --query 'data[0].id' --raw-output)
if [ -z "$IGW" ]; then
  IGW=$(oci network internet-gateway create -c "$C" --vcn-id "$VCN" --is-enabled true \
          --display-name fah-igw --wait-for-state AVAILABLE --query data.id --raw-output)
fi
oci network route-table update --rt-id "$RT" --force --route-rules \
  "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$IGW\"}]" >/dev/null
oci network security-list update --security-list-id "$SL" --force \
  --egress-security-rules '[{"destination":"0.0.0.0/0","protocol":"all","isStateless":false}]' \
  --ingress-security-rules '[
    {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":22,"max":22}}},
    {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":80,"max":80}}},
    {"source":"0.0.0.0/0","protocol":"1","isStateless":false,"icmpOptions":{"type":3,"code":4}}]' >/dev/null
SUB=$(first oci network subnet list -c "$C" --vcn-id "$VCN" --display-name fah-subnet --query 'data[0].id' --raw-output)
if [ -z "$SUB" ]; then
  SUB=$(oci network subnet create -c "$C" --vcn-id "$VCN" --cidr-block 10.0.0.0/24 --display-name fah-subnet \
          --dns-label fahsub --route-table-id "$RT" --security-list-ids "[\"$SL\"]" \
          --wait-for-state AVAILABLE --query data.id --raw-output)
fi
echo "fah-vcn ready: ports 22 and 80 open"

say "Virtual machine"
ID=$(first oci compute instance list -c "$C" --display-name "$NAME" --lifecycle-state RUNNING --query 'data[0].id' --raw-output)
image_for() {
  local v img
  for v in 24.04 22.04; do
    img=$(first oci compute image list -c "$C" --operating-system "Canonical Ubuntu" --operating-system-version "$v" \
            --shape "$1" --sort-by TIMECREATED --sort-order DESC --limit 1 --query 'data[0].id' --raw-output)
    [ -n "$img" ] && { echo "$img"; return; }
  done
}
if [ -z "$ID" ]; then
  ADS=$(oci iam availability-domain list -c "$C" --query 'data[].name' --raw-output | tr -d '[]", ' | grep -v '^$')
  for SHAPE in VM.Standard.A1.Flex VM.Standard.E2.1.Micro; do
    IMG=$(image_for "$SHAPE")
    [ -n "$IMG" ] || continue
    EXTRA=()
    [ "$SHAPE" = VM.Standard.A1.Flex ] && EXTRA=(--shape-config '{"ocpus":1,"memoryInGBs":6}')
    for AD in $ADS; do
      echo "Trying $SHAPE in $AD ..."
      if ID=$(oci compute instance launch -c "$C" --availability-domain "$AD" --shape "$SHAPE" "${EXTRA[@]}" \
                --image-id "$IMG" --subnet-id "$SUB" --assign-public-ip true --display-name "$NAME" \
                --ssh-authorized-keys-file ~/.ssh/fah.pub --wait-for-state RUNNING \
                --query data.id --raw-output 2>/tmp/fah-launch.err); then
        break 2
      fi
      ID=""
      grep -o '"message": "[^"]*"' /tmp/fah-launch.err | head -1 || true
    done
  done
  [ -n "$ID" ] || { echo "No free capacity right now. Run this script again later." >&2; exit 1; }
fi
IP=$(oci compute instance list-vnics --instance-id "$ID" --query 'data[0]."public-ip"' --raw-output)
echo "VM \"$NAME\" is running at $IP"

say "GitHub access for the VM (read-only deploy key)"
echo "Open https://github.com/$REPO/settings/keys/new"
echo "Title: oracle-vm   Key (copy the whole line below), leave 'Allow write access' unchecked:"
echo
cat ~/.ssh/fah_github.pub
echo
read -rp "Press Enter after you've clicked 'Add key' on GitHub... " _

say "Installing the service on the VM"
SSH=(ssh -i ~/.ssh/fah -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)
for i in $(seq 1 30); do "${SSH[@]}" "ubuntu@$IP" true 2>/dev/null && break; echo "waiting for SSH ($i)"; sleep 10; done
scp -i ~/.ssh/fah -o StrictHostKeyChecking=accept-new ~/.ssh/fah_github "ubuntu@$IP:.ssh/github_deploy"
"${SSH[@]}" "ubuntu@$IP" 'chmod 600 ~/.ssh/github_deploy &&
  printf "Host github.com\n  IdentityFile ~/.ssh/github_deploy\n  StrictHostKeyChecking accept-new\n" > ~/.ssh/config'
"${SSH[@]}" -t "ubuntu@$IP" "if [ -d fah ]; then git -C fah pull --ff-only; else git clone git@github.com:$REPO.git fah; fi && cd fah && sudo bash deploy/oracle-setup.sh"

cat > ~/fah-ssh.sh <<EOS
#!/usr/bin/env bash
# Open a shell on the fah VM:  bash ~/fah-ssh.sh
exec ssh -i ~/.ssh/fah ubuntu@$IP "\$@"
EOS
say "Done. Site: http://$IP/   (shell on the VM later: bash ~/fah-ssh.sh)"
