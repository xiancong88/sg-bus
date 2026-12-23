# Deploying on Oracle Cloud Always Free

The poller runs all day on a small VM; Neon's free tier only wakes for the daily job.

## 1. Create the VM

- **Sign up with Singapore as your home region.** Always Free resources can only be created
  in the home region, and it can't be changed later. Singapore also keeps requests to LTA fast.
- **Compute → Instances → Create instance**
  - Image: **Ubuntu 24.04** (pick the aarch64 / Arm build)
  - Shape: **VM.Standard.A1.Flex**, **1 OCPU, 6 GB memory** (half the Always Free Arm
    allowance; the other half is left for an app server later)
  - Add your SSH public key
- "Out of capacity"? Try another availability domain, or retry later.

The poller only makes outbound requests, so no ingress rules are needed.

## 2. Install

```bash
ssh ubuntu@<vm-ip>
sudo apt update && sudo apt install -y python3-venv git
git clone https://github.com/xiancong88/sg-bus.git sg-bus-history && cd sg-bus-history
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env && nano .env    # LTA key and Neon connection string
```

## 3. First run

The poller reads its timetable and ridership from a local cache that `daily.py` fills, so
run that once by hand:

```bash
set -a && . ./.env && set +a
.venv/bin/python daily.py          # syncs LTA data into Neon, fills the local cache
.venv/bin/python poller.py --dry-run
```

If `daily.py` can't download the ridership file (e.g. before the 10th of the month), load
one you downloaded: `.venv/bin/python load_ridership.py --file transport_node_bus_YYYYMM.zip`,
then run `daily.py` again.

## 4. Run as services

```bash
sudo cp deploy/sg-bus-poller.service deploy/sg-bus-daily.service deploy/sg-bus-daily.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sg-bus-poller sg-bus-daily.timer
```

The poller restarts itself if it crashes or the VM reboots. The daily job runs at 04:30
Singapore time.

## 5. Check on it

```bash
journalctl -u sg-bus-poller -f                # live poller log: polls, failures, arrivals per minute
journalctl -u sg-bus-daily --since yesterday  # last daily job
systemctl list-timers sg-bus-daily.timer      # next run
du -h data/                                    # local store (~180 MB per day of detail, 14 days kept)
```

In the first week, also check the instance's CPU graph in the Oracle console: Oracle may
reclaim Always Free instances it considers idle.

## Updating

```bash
cd ~/sg-bus-history && git pull && .venv/bin/pip install -r requirements.txt
sudo systemctl restart sg-bus-poller
```

Restarting the poller loses about a minute of arrivals: the first poll of each stop after a
start has nothing to compare against.
