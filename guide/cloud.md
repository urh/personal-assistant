# Cloud

You need one always-on Linux VM. The assistant, the WhatsApp bridge, and the card browser all run on it. Nothing here has to be reachable from the public internet. SSH is enough.

## Kamatera (Israel)

Use this when the credit-card sites (MAX, Isracard, Amex Israel) are part of the setup. Those logins are happier from an Israeli address.

1. Create a VM in the Tel Aviv region.
2. Ubuntu 24.04, 2 vCPU, 4 GB RAM, 40 GB SSD.
3. Add your SSH key. Do not enable a web panel password you will forget.
4. Note the monthly price before you confirm. It is the main cost of this project.

## Hetzner (Europe)

Use this when you want the lower price and you are willing to move if a bank login rejects the foreign IP.

1. Create a CX or CAX instance, Ubuntu 24.04, at least 4 GB RAM.
2. SSH key only. No root password login.
3. If a card scrape later fails at login and the same scrape works from an Israeli IP, move the box to Kamatera. Do not start by buying both.

## Either way

- Timezone: `Asia/Jerusalem` if the household is in Israel. The daily status and "this month" math assume that clock.
- Firewall: allow SSH from your IP. Do not publish port 8080 (WhatsApp bridge) or the dashboard.
- Updates: unattended security upgrades on.
- Disk: scraped JSON and the WhatsApp session live on this disk. They are not in git. Back them up if you care, and encrypt the backup.

A Mac is fine for reading this repo and for `npm run dev` on the demo data. The systemd units, the bridge, and the card sandbox are Linux.
