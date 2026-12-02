# Hosting on an Oracle Cloud Always Free VM

The service (`python -m fah serve` in Docker) runs the web app and the hourly
collector in one container, with the SQLite database on the VM's disk. Oracle's
Always Free tier includes a small VM that stays on around the clock at no cost.

## Quick way: one script in Oracle Cloud Shell (about 10 minutes)

1. Sign in to https://cloud.oracle.com and open **Cloud Shell** (the `>_` icon at
   the top right of the console).
2. In the Cloud Shell bar, open its menu and choose **Upload**, then pick
   `deploy/oracle-cloudshell.sh` from the project folder.
3. Run `bash oracle-cloudshell.sh`.

It creates the network (SSH and port 80 open) and an Always Free Ubuntu VM, then
prints a read-only deploy key: add it at
https://github.com/cjg9/wow-forever-ah/settings/keys/new and press Enter. It then
installs the service on the VM, where you type the Blizzard client ID and secret
when asked (they stay on the VM). It ends by printing the site address. If Ampere
capacity is full everywhere it falls back to the E2.1.Micro shape; if that is full
too, run it again later. `bash ~/fah-ssh.sh` in Cloud Shell opens a shell on the VM.

The manual steps below do the same thing by hand.

## 1. Create the account and the VM (about 15 minutes)

1. Sign up at https://www.oracle.com/cloud/free/. A card is asked for to verify
   identity; Always Free resources are not charged. The **home region** you pick
   is permanent, and the Ampere VMs below are sometimes out of capacity in busy
   regions, so pick one near you that isn't the busiest (for example US West).
2. In the console: **Compute > Instances > Create instance**.
   * Image: **Canonical Ubuntu 24.04**.
   * Shape: **Ampere VM.Standard.A1.Flex**, 1 OCPU and 6 GB memory (free). If it
     says out of capacity, use **VM.Standard.E2.1.Micro** (also free; 1 GB is enough).
   * Networking: keep the defaults, with **Assign a public IPv4 address** on.
   * SSH keys: **Generate a key pair for me** and download the private key.
   * Create, then copy the instance's **Public IP address**.
3. Open the web port: on the instance page click the **subnet**, then its
   **Default Security List > Add Ingress Rules**: source CIDR `0.0.0.0/0`,
   protocol TCP, destination port `80`.

## 2. Install the service (about 5 minutes)

From your PC (PowerShell works), connect with the downloaded key:

```bash
ssh -i path\to\ssh-key.key ubuntu@<public-ip>
```

On the VM:

```bash
git clone https://github.com/<you>/<repo>.git fah
cd fah
sudo bash deploy/oracle-setup.sh
```

For a private repo, `git clone` asks for your GitHub username and a personal
access token (GitHub > Settings > Developer settings > Fine-grained tokens, with
read access to that one repo) instead of your password.

The script installs Docker, opens port 80 in the VM's own firewall, asks once for
the Blizzard client ID and secret (saved in `/opt/fah/fah.env`, readable only by
root, never in the repo), builds the image and starts it. It restarts on its own
after crashes and reboots. When it finishes it prints the site address,
`http://<public-ip>/`.

On a fresh database the first start imports the recipes (a few minutes) and the
first collection round runs right away, so the heatmap fills in after about two
hourly snapshots.

## 3. Optional: bring your existing data

From your PC, in the project folder (stop `collect` there first):

```bash
scp -i path\to\ssh-key.key fah.sqlite ubuntu@<public-ip>:/tmp/
```

Then on the VM:

```bash
sudo docker stop fah && sudo mv /tmp/fah.sqlite /opt/fah/data/fah.sqlite && sudo docker start fah
```

Anything older than 24 hours is dropped after the first round.

## Everyday use

| Task | Command on the VM |
| --- | --- |
| See the collector's log | `sudo docker logs -f fah` |
| Deploy new code | `cd ~/fah && git pull && sudo bash deploy/oracle-setup.sh` |
| Change credentials | `sudo nano /opt/fah/fah.env`, then `sudo docker restart fah` |
| Status (JSON) | `curl http://127.0.0.1/api/status` |

## Good to know

* **Idle reclaim:** Oracle may reclaim Always Free VMs that stay nearly idle
  (very low CPU, network and memory use) for 7 days, and this service is light.
  Upgrading the account to **Pay As You Go** (Billing > Upgrade) removes that
  rule; Always Free resources still cost nothing there. Set a budget alert at
  $1 if you do, to catch anything that isn't free.
* **No login:** anyone with the address can view the heatmap. It only shows
  public auction data, and nothing on the site can change data or spend gold.
* **HTTPS / a name:** the site is plain `http://` on the IP. A free domain via
  Cloudflare (or DuckDNS) plus a Caddy container can add HTTPS later.
