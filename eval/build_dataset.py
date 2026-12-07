#!/usr/bin/env python3
"""Write eval/data/corpus.jsonl and eval/data/queries.json.

Every memory here is invented. They are notes a fictional person (Priya) might
keep while running a home server and the IT for a small bike shop (Northgate
Cycles). Hostnames use .home.arpa and .example, addresses come from the
documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24), and no
note describes a real system.

The corpus is built to be hard in the ways a real memory store is hard:
clusters of notes on one topic, dated chains where a later note settles an
earlier one, near-duplicates, and a few long runbooks that contain most
common words. Each query has one target note; near-verbatim copies of the
target also count as hits (see evaluate.py).
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))

M = {}


def m(key, text):
    assert key not in M, key
    M[key] = " ".join(text.split()) if "\n\n" not in text else "\n\n".join(
        " ".join(p.split()) for p in text.strip().split("\n\n"))


# ─── Backups ─────────────────────────────────────────────────────────────
m("bk_layout", """Backup layout for the home server (pantry.home.arpa): borg runs nightly at 02:30 from
a systemd timer and writes to the repo on nas-02.home.arpa over SSH. A second job pushes the same
archives to object storage once a week on Sunday. Retention is 7 daily, 4 weekly, 6 monthly.""")
m("bk_stopped", """2025-03-02: nightly borg backups to nas-02 had silently stopped for 19 days. Cause: when
I rewrote the compose file for the backup container I dropped BORG_PASSCOMMAND, so borg prompted
for a passphrase with no terminal and exited with code 2. The timer still showed success because
the wrapper script ignored the exit code.""")
m("bk_stopped_fix", """2025-03-04: fixed the silent backup failure. The wrapper now runs with set -euo pipefail,
the exit code reaches systemd, and a failed run sends an ntfy alert to my phone. Restored BORG_PASSCOMMAND
in the compose file and ran a manual backup to close the 19-day gap.""")
m("bk_restore_test", """Quarterly restore drill, done 2025-04-12: restored the Paperless media folder and the
Postgres dump from last Sunday's archive into a scratch VM, started the stack and searched for a known
invoice. Took 41 minutes end to end. Next drill due in July.""")
m("bk_offsite_cost", """Offsite backup cost check: object storage for the weekly push is about 380 GB after
dedup and costs roughly $2.10 a month. Egress for a full restore would be around $4. Cheap enough that
keeping a year of monthlies offsite is fine.""")
m("bk_nas_disk", """nas-02 disk 3 (WD Red, serial ends 7F2K) started logging reallocated sectors in May
2025. SMART count went from 0 to 48 in a week. Ordered a replacement and swapped it on 2025-05-20; the
RAID rebuild took 14 hours.""")
m("bk_shop_pos_export", """The shop POS has no backup of its own. I export the product catalogue and the
customer list as CSV every Friday from the admin page and drop them in the shop share on nas-02, which
borg then picks up. Sales history lives with the POS vendor and can be re-downloaded.""")
m("bk_phone_photos", """Phone photos: both phones sync to Nextcloud over the home Wi-Fi only. Nextcloud's data
folder is in the nightly borg run, so photos are backed up within a day of arriving.""")
m("bk_borg_compact", """Remember that borg prune does not free space on its own any more; borg compact has to
run after prune. Added it to the weekly job after the nas-02 repo grew past 900 GB even though
retention should have kept it near 600.""")

# ─── DNS and network ─────────────────────────────────────────────────────
m("dns_setup", """Home DNS: Pi-hole on pi-dns.home.arpa (192.0.2.53) forwards to a local Unbound resolver,
so no upstream DNS provider sees the queries. The router hands out 192.0.2.53 as the only DNS server
over DHCP.""")
m("dns_outage", """2025-02-11 evening: the whole house lost internet, or seemed to. Actually only DNS was
down: the SD card in pi-dns had gone read-only and Pi-hole could not write its database, so FTL stopped
answering. Pointing the router at a second resolver brought everything back.""")
m("dns_outage_fix", """After the pi-dns SD card failure I moved Pi-hole to boot from a USB SSD and added a
second instance on pantry as a fallback. The router now hands out both resolvers, primary first.""")
m("dns_split", """Split DNS for the shop: northgate-cycles.example resolves to the public web host from
outside, and inside the shop the Pi-hole local records point pos-sync.northgate-cycles.example at the
back-office mini PC.""")
m("net_vlans", """VLAN plan at home: 10 trusted, 20 IoT, 30 guest, 40 cameras. IoT and cameras cannot
start connections to the trusted VLAN. The cameras have no internet access at all; the NVR pulls from
them.""")
m("net_router_fw", """Router firmware rule: don't update the shop router during trading hours. The last
update rebooted it twice and took the card terminals offline for eleven minutes on a Saturday.""")
m("net_wireguard", """Remote access is WireGuard on the home router, port 51820/udp. Each device has its
own peer and key. The phone profile only routes the home subnets, not all traffic, so mobile data still
goes straight out.""")
m("net_isp_ipv6", """The ISP started handing out IPv6 prefixes in January 2025. I left IPv6 disabled on
the IoT VLAN because two of the smart plugs ignore the firewall rules when they get a global address.""")
m("net_shop_wifi", """Shop Wi-Fi: staff network is WPA3 on the back-office access point, customer guest
network is captive-portal-free with client isolation and a 10 Mbit/s cap per device. Password for guests
is on the counter card and changes each quarter.""")
m("net_mtu", """Odd one: large uploads from the shop to the web host stalled until I set the WireGuard
MTU to 1380. Small requests were fine, which made it look like an application bug for a whole
afternoon.""")

# ─── Home Assistant ──────────────────────────────────────────────────────
m("ha_garage", """Home Assistant automation ha-garage-door-close: if the garage door has been open for 20
minutes after sunset and nobody is in the garage zone, close it and send a notification. Uses the
tilt sensor, not the opener's own state, because the opener lies after a power cut.""")
m("ha_hotwater", """Hot water: the heat pump runs from 10:00 to 14:00 when the solar export is highest,
with a boost at 05:30 in winter if the tank is under 45 °C. Moved it off the overnight tariff in
October.""")
m("ha_zigbee", """Zigbee runs through zigbee2mqtt with the coordinator on a USB extension cable, away
from the server's USB 3 ports, which were drowning out the 2.4 GHz signal. Pairing range improved
noticeably.""")
m("ha_zigbee_channel", """Moved the Zigbee network from channel 11 to channel 25 so it stops overlapping
with the 2.4 GHz Wi-Fi on channel 1. Had to re-pair three battery sensors afterwards.""")
m("ha_solar", """Solar inverter integration polls the inverter's local API every 30 seconds. Cloud polling
was rate-limited and kept going unavailable around midday, which is exactly when the hot water
automation needs it.""")
m("ha_upgrade_break", """2025-06-03: the Home Assistant 2025.6 upgrade broke the solar integration (a renamed
sensor entity). The hot water automation then never fired and the tank went cold. Rolled back, fixed
the entity id in the automation, upgraded again.""")
m("ha_kids_lights", """Kids' bedroom lights fade to 20% at 19:30 on school nights and turn off at 20:15.
Weekends and school holidays use the holiday calendar from the school's ICS feed to skip it.""")
m("ha_backup", """Home Assistant makes its own backup daily at 04:00 and keeps three. Those land in the
config folder, which borg also backs up, so there are two layers.""")

# ─── Nextcloud, Paperless, apps ──────────────────────────────────────────
m("nc_php_memory", """Nextcloud showed 'Allowed memory size exhausted' during large photo uploads. Raised
PHP_MEMORY_LIMIT to 1G in the container environment and set PHP_UPLOAD_LIMIT to 16G. The admin
overview warnings cleared after a restart.""")
m("nc_cron", """Nextcloud background jobs were set to AJAX, so they only ran when someone had the web UI
open. Switched to a system cron calling cron.php every 5 minutes from the host.""")
m("nc_upgrade_28", """Nextcloud upgrade path note: you cannot skip major versions. Going from 27 to 29 meant
27 → 28 → 29 with the occ upgrade between each, and the photos app had to be disabled during the
28 step.""")
m("pl_setup", """Paperless-ngx scans arrive from the shop's scanner via an SMB share into the consume
folder. OCR language is English, and documents are tagged by correspondent using auto-matching on the
supplier's account number in the header.""")
m("pl_postgres_pin", """Decision: keep Paperless on Postgres 16 for now. The 17 upgrade needs a dump and
restore, and the Paperless docs still list 16 as tested. Revisit after the next Paperless major.""")
m("pl_redis_oom", """paperless-redis kept getting OOM-killed at 128 MB during a big re-index. Raised its
memory limit to 512 MB and set maxmemory-policy to allkeys-lru so it degrades instead of dying.""")
m("pl_invoice_rule", """Paperless rule: anything from the parts wholesaler with 'credit note' in the body
gets the tag credit-note and the custom field 'amount' extracted, so the bookkeeper can filter
credits in one click.""")
m("jf_transcode", """Jellyfin hardware transcoding uses the Intel iGPU via /dev/dri/renderD128 passed into
the container. Tone mapping for HDR only worked after installing the intel-media driver variant,
not the default one.""")
m("jf_subtitles", """Jellyfin was burning in subtitles for every PGS track, which forced a transcode even
on direct-play clients. Turned off 'always burn in' and let clients render text subtitles.""")
m("gitea_runner", """Gitea Actions runner lives on pantry as act-runner in Docker. It needs the docker socket
mounted for container jobs, so it only runs jobs from my own repos, never from forks.""")
m("gitea_backup", """Gitea dump runs weekly into the backup folder. Restoring it on a new box needs the same
app.ini SECRET_KEY, which is in the password manager, not in the dump.""")

# ─── Monitoring ──────────────────────────────────────────────────────────
m("mon_stack", """Monitoring: Prometheus scrapes node exporter on pantry, nas-02 and the shop mini PC;
Grafana for dashboards; Alertmanager sends to ntfy. Retention is 30 days, which fits in 6 GB.""")
m("mon_disk_alert", """Alert rule DiskWillFillIn24h uses predict_linear over 6 hours of node_filesystem_avail
data. It fired on 2025-01-19 when the Jellyfin transcode cache grew without limit; capped the cache at
40 GB.""")
m("mon_false_alerts", """The shop mini PC's node exporter alerts kept flapping every evening. It was the
shop's smart plug turning the PC off at closing time. Added a silence from 18:30 to 07:30 and an
inhibit rule for the whole shop job.""")
m("mon_uptime", """External uptime checks hit northgate-cycles.example every minute from a free monitoring
service, so a home internet outage doesn't hide a site outage.""")
m("mon_temps", """pantry's CPU sits around 48 °C idle and hit 86 °C during a Jellyfin 4K transcode with
the case fan clogged. Cleaned the filter; peak dropped to 71 °C.""")

# ─── The shop ────────────────────────────────────────────────────────────
m("shop_pos", """Northgate Cycles POS runs on two Android tablets at the counter. Card payments go through
a separate terminal paired by Bluetooth. If the tablets lose internet the POS keeps taking cash sales
offline and syncs later; card payments need the terminal's own 4G fallback.""")
m("shop_printer", """Receipt printer is an 80 mm thermal printer on the shop LAN at 198.51.100.40. It
needs a static lease or the POS loses it after the router reboots.""")
m("shop_printer_paper", """Receipt printer paper jams turned out to be the cheap rolls from the stationery
shop, which have a thicker core. Buy the 80x80 rolls from the POS supplier instead.""")
m("shop_website", """The shop website is WooCommerce on a managed host. Stock levels sync from the POS
every 15 minutes through a plugin. The plugin's sync log is under WooCommerce > Status > Logs.""")
m("shop_stock_sync_bug", """2025-05-08: online orders were selling bikes that had already gone in the shop.
The POS sync plugin had stopped after its licence key expired on 2025-04-30 and failed without any
notice. Renewed the licence and added an uptime check on the sync endpoint.""")
m("shop_order_emails", """Order confirmation emails from the website were landing in spam at two big
mail providers. Added SPF and DKIM for northgate-cycles.example and a DMARC record at p=none first,
then quarantine after two weeks of clean reports.""")
m("shop_dmarc_reports", """DMARC aggregate reports go to a separate mailbox. The only failures after the
switch to quarantine were the old newsletter tool sending as the shop domain without DKIM; moved
newsletters to a subdomain.""")
m("shop_staff_accounts", """Every staff member gets their own POS login and their own email account. When
someone leaves: disable the POS user the same day, convert the mailbox to shared for a month, then
delete. Hannah left in March 2025 and this went fine.""")
m("shop_cctv", """Shop CCTV: four cameras on the camera VLAN recording to the NVR in the back office,
14 days of retention. The NVR has no internet route; footage is pulled over the VPN when needed.""")
m("shop_eftpos_outage", """2025-04-05, Saturday: the card terminal dropped off for about eleven minutes.
Cause was the router rebooting after an automatic firmware update. Turned off automatic updates on
the shop router.""")
m("shop_service_booking", """Service bookings for repairs go through a booking page on the website.
Each booking creates a calendar event in the workshop calendar and an email to Marcus, who runs the
workshop.""")
m("shop_service_reminder", """Customers get a reminder SMS the day before their service booking at 17:00.
The SMS provider charges about 6 cents each; costs about $15 a month in the busy season.""")
m("shop_accounting", """Bookkeeping: the POS exports daily sales summaries to the accounting software
overnight. Supplier bills come from Paperless; the bookkeeper (Ollie) reconciles every Monday.""")
m("shop_ebike_battery", """Workshop rule from Marcus: e-bike batteries in for service are stored in the
fireproof cabinet, never charged unattended overnight. Charging only happens on the bench while
someone is in the workshop.""")
m("shop_wholesaler_api", """The parts wholesaler offers a stock-availability API. We tried it to show
'available in 2 days' on the website, but its rate limit is 60 requests an hour, far too low to check
every product page. Parked it.""")
m("shop_domain_renewal", """northgate-cycles.example renews every year on 14 August. Auto-renew is on with
the shop card; the registrar emails Priya 30 days before.""")

# ─── Decisions and preferences ───────────────────────────────────────────
m("dec_no_k8s", """Decision: no Kubernetes at home. Docker Compose per stack, one folder per stack under
/srv/stacks, each in git. Kubernetes would be more to maintain than everything it would run.""")
m("dec_updates", """Update policy: containers update weekly via a pull-and-recreate job on Sunday
mornings, except databases, which are pinned to a major version and updated by hand.""")
m("dec_secrets", """Secrets live in the password manager and in .env files that are never committed. Each
stack has an .env.example with the variable names and no values.""")
m("dec_shop_cloud", """Decision for the shop: keep customer-facing things (website, POS, email) on hosted
services and keep only scanning, CCTV and file shares on-site. If the back office floods, the shop
can still trade.""")
m("pref_alerts", """Alert preference: only page for things that need action within a day. Everything
else goes into a daily digest email at 07:00.""")
m("pref_docs", """Each stack folder has a README with what it is, how to restore it and who uses it. If
it isn't written down, the next person (or me in a year) won't know.""")

# ─── Personal and household ──────────────────────────────────────────────
m("car_service", """The car's next service is due at 75,000 km or in November, whichever comes first. Last
service was at 60,200 km on 2025-05-14 at the workshop on the corner. They mentioned the rear brake
pads would need doing next time.""")
m("car_rego", """Car registration renews on 3 September. The reminder comes by email, not post.""")
m("school_calendar", """School terms for 2025: term 3 starts 14 July, ends 19 September. The school
publishes an ICS feed, which Home Assistant and the family calendar both subscribe to.""")
m("garden_tomatoes", """Tomatoes: the cherry tomatoes in the north bed did well; the beefsteaks in pots
split after heavy rain. Next season, water the pots on a timer and mulch more.""")
m("recipe_dal", """Dal that the kids actually eat: red lentils, one onion, garlic, ginger, a tin of tomatoes,
turmeric, a little garam masala, coconut milk at the end. No chilli in the pot; chilli oil on the
side.""")
m("insurance_contents", """Home contents insurance renews in February. The server and NAS are listed
as specified items with their purchase receipts in Paperless under the tag insurance.""")
m("dentist", """Dentist recall for both kids every six months; next one is in October. The practice
books online and sends a text two days before.""")
m("bike_commute", """My own commuter bike: chain replaced at 4,000 km, cassette still fine. Tubeless
sealant needs topping up every three months or so; last done in June.""")
m("power_bill", """Electricity: since moving the hot water to the solar window, the quarterly bill dropped
from about $410 to $290. The feed-in tariff fell in July, so self-consumption matters more than
export now.""")
m("holiday_plan", """Holiday in the September school break: four nights at the coast. The house sitter
needs the alarm code (in the password manager, shared vault) and the garden watering schedule.""")

# ─── Near-duplicates and dated chains ────────────────────────────────────
m("bk_layout_dup", """Backup layout for the home server (pantry.home.arpa): borg runs nightly at 02:30 from
a systemd timer and writes to the repo on nas-02.home.arpa over SSH. A second job pushes the same
archives to object storage once a week on Sunday. Retention is 7 daily, 4 weekly, 6 monthly. Still
current as of June.""")
m("shop_sync_plan", """Plan: replace the POS-to-website stock sync plugin with the POS vendor's own
integration when it supports WooCommerce variations. Until then keep the plugin and its uptime
check.""")
m("shop_sync_plan_done", """STATUS 2025-09-01: moved to the POS vendor's native WooCommerce integration now
that it handles variations. The old sync plugin and its licence are cancelled; the uptime check now
watches the vendor's webhook endpoint.""")
m("pl_pg17_done", """STATUS 2025-10-20: Paperless moved to Postgres 17 after the Paperless 2.x major listed
it as tested. Dump and restore took 6 minutes; the old 16 volume is kept for a month.""")
m("ha_tariff_old", """Old setup (before October 2024): hot water ran on the overnight off-peak tariff from
23:00 to 05:00 with no solar logic at all.""")

# ─── Errors and identifiers ──────────────────────────────────────────────
m("err_cert", """Browsers showed NET::ERR_CERT_DATE_INVALID for grafana.home.arpa. The internal CA's
intermediate had expired on 2025-07-01; the leaf certs were fine. Reissued the intermediate with a
five-year life and re-signed the leaves.""")
m("err_502", """Caddy returned 502 for paperless.home.arpa after a host reboot because the Paperless
container started before the network it was attached to. Added depends_on with a healthcheck on
the database.""")
m("err_smb", """Scanner error 0x80070005 when saving to the Paperless consume share: access denied. The
share's user had been recreated with a new UID and the folder still belonged to the old one. chown
fixed it.""")
m("err_disk_sdb", """pantry's sdb3 (the media partition) went read-only after an unclean shutdown in a storm.
fsck found orphaned inodes; no data lost. Added the server to the UPS's shutdown signal so it shuts
down cleanly next time.""")
m("err_zfs_scrub", """nas-02 weekly scrub found 3 checksum errors on disk 2, all repaired from parity. SMART is
clean, so it's probably a cable. Reseated the SATA cable and watching the next two scrubs.""")
m("err_oom_jellyfin", """jellyfin container was OOM-killed with exit code 137 during a library scan with
thumbnail extraction on. Gave it a 3 GB memory limit and turned trickplay generation off for the old
DVD rips.""")
m("err_dns_rebind", """Home Assistant's companion app couldn't connect from inside the house:
ERR_NAME_NOT_RESOLVED for ha.home.arpa. The router's DNS rebind protection was blocking answers that
pointed to a private address. Whitelisted home.arpa.""")
m("err_woo_429", """Website checkout failed with HTTP 429 from the payment gateway during the Boxing Day
sale. The gateway's per-minute limit was hit by the stock sync plugin's retries, not by customers.
Backed off the plugin to 15-minute batches.""")
m("err_ups_nut", """NUT on pantry lost the UPS with 'Data stale' every few days. The USB cable was the
problem; a shorter one fixed it. UPS shutdown threshold is 40% battery.""")
m("err_borg_lock", """borg failed with 'Failed to create/acquire the lock' after the NAS rebooted mid-backup.
Ran borg break-lock on the repo after checking no other borg process was running.""")

# ─── Long notes (runbooks) ───────────────────────────────────────────────
m("long_restore_runbook", """Full restore runbook for pantry, the home server. Use this if the boot disk dies
or the box is stolen.

First, get a machine running Debian stable with Docker and the compose plugin. Install borg from the
distribution packages. Copy the SSH key for the backup repo from the password manager and check that
you can list archives on nas-02. If nas-02 is gone too, use the offsite copy in object storage; the
credentials are in the password manager under backups.

Second, restore /srv/stacks from the newest archive. Each stack folder has its own README and an
.env.example; the real .env files are in the archive. Restore the Postgres dumps into fresh
containers before starting the apps that need them: Paperless, Gitea and Nextcloud.

Third, bring the stacks up one at a time in this order: reverse proxy, DNS fallback, databases,
Paperless, Nextcloud, Gitea, Home Assistant, Jellyfin, monitoring. Check each one in the browser
before moving on. Home Assistant needs the Zigbee coordinator plugged in before it starts, or
zigbee2mqtt will create a new network.

Fourth, check the timers: borg nightly, borg compact weekly, Gitea dump weekly, Nextcloud cron every
five minutes. Run one backup by hand and confirm it reaches nas-02.

Finally, update the router's DHCP reservation if the new machine has a different MAC address, and
check that the shop can still reach the scan share over the VPN. Write down anything that was
missing from this runbook.""")
m("long_shop_opening", """Shop opening and closing checklist for whoever is on the counter, including the
IT bits.

Opening: turn on the back-office mini PC if the smart plug hasn't. Check both POS tablets are logged
in and show the green sync tick. Wake the card terminal and run a one-cent test if it was offline
overnight. Check the receipt printer has paper and prints the test slip. Check the workshop calendar
for today's service bookings and print the job cards. Look at the order emails from the website and
pull any click-and-collect items.

During the day: if the internet drops, keep selling; the POS works offline for cash and the card
terminal falls back to 4G. Don't restart the router while customers are paying. If a customer needs
the guest Wi-Fi, the password is on the counter card.

Closing: run the end-of-day report on the POS and check the card totals match the terminal. Put
e-bike batteries in the fireproof cabinet. Lock the back office. The smart plug turns the mini PC
off at 18:30; don't turn it off by hand while the nightly export is running. If anything broke
today, write it in the shop log so Priya sees it.""")
m("long_network_doc", """Network overview for home and shop, kept so that someone other than me can find
their way around.

Home: the router does DHCP, firewalling and WireGuard. VLAN 10 is trusted devices, 20 is IoT, 30 is
guest, 40 is cameras. DNS is Pi-hole on pi-dns with Unbound, and a fallback Pi-hole on pantry. The
server pantry runs Docker stacks; nas-02 holds backups and media. Home Assistant runs on pantry with
a Zigbee coordinator on a USB extension cable.

Shop: a separate router on a business internet plan. Staff Wi-Fi and guest Wi-Fi are separate
networks. The POS tablets and card terminal are on the staff network. The receipt printer has a
static lease. The back-office mini PC runs the scan share for Paperless and the pos-sync helper. CCTV
is on its own VLAN with no internet route.

Between them: the shop router has a WireGuard tunnel to home so the scanner can reach Paperless and
so I can reach the NVR. If the tunnel is down, scans queue on the mini PC and are picked up later.

Monitoring covers pantry, nas-02 and the shop mini PC; alerts go to ntfy, and a daily digest goes
out at 07:00. External uptime checks watch the shop website.""")
m("long_year_review", """Notes from the 2024 year-in-review for the home setup and the shop, written over
the holidays.

What went well: backups ran almost all year, the move to Docker Compose per stack made upgrades
boring, Paperless saved the bookkeeper hours every month, and the solar hot water change cut the
power bill. The shop website handled the Boxing Day sale apart from the payment gateway hiccup.

What went badly: too many things failed silently. The DNS SD card, the stock sync licence and the
backup passphrase all failed without telling anyone, and each one was found by a person noticing
something odd. Alerts were noisy in the evenings because of the shop PC's smart plug, which trained
everyone to ignore them.

Plans for the year: make every scheduled job report failure loudly, cut alert noise, run restore
drills each quarter, and write a README for every stack. Move the shop's stock sync to the vendor's
own integration when it is ready. Replace the oldest disk in nas-02 before it fails rather than
after.""")

# ─── More distractors (share words with targets) ─────────────────────────
m("dx_backup_phone", """Phone backups: the kids' tablets back up to the family cloud account, not to
Nextcloud. That's fine; nothing on them would be missed.""")
m("dx_dns_shop", """The shop has no local DNS server; it uses the router's resolver. Only the split DNS
record for pos-sync matters, and it lives in the router's static host list.""")
m("dx_ha_notifications", """Home Assistant notifications go to the companion app; critical ones (water leak,
smoke) are set as critical alerts so they ring through Do Not Disturb.""")
m("dx_ha_leak", """Water leak sensors under the kitchen sink, the laundry tub and the hot water unit. A leak
closes the motorised valve on the main and sends a critical alert.""")
m("dx_printer_home", """Home printer is a mono laser on the trusted VLAN; it scans to the same Paperless
consume share as the shop scanner, through a separate folder.""")
m("dx_nc_photos", """Nextcloud Memories app is used for browsing photos by date and place. Face recognition
is off; it was slow and not wanted.""")
m("dx_mon_shop_pc", """The shop mini PC is an N100 box with 16 GB RAM. It runs the scan share, the pos-sync
helper and node exporter, and nothing else.""")
m("dx_borg_keys", """Each borg repo has its own SSH key restricted with borg serve --restrict-to-path in
authorized_keys, so a stolen key can only reach that one repo.""")
m("dx_woo_plugins", """Website plugin list is kept short: WooCommerce, the payment gateway, the shipping
calculator, the booking page and SEO. Every extra plugin is another thing to update.""")
m("dx_router_backup", """Router configs for home and shop are exported after every change and kept in the
infra git repo, with passwords stripped out.""")
m("dx_ups_runtime", """The home UPS gives about 25 minutes for pantry, nas-02 and the router together. The
shop has a smaller UPS just for the router and the card terminal's base.""")
m("dx_jellyfin_users", """Jellyfin users: one per family member; the kids' accounts are limited to G and PG
ratings and can't see the 'adults' library.""")
m("dx_gitea_mirrors", """Gitea mirrors a handful of upstream projects I depend on, so builds still work if
an upstream repo disappears.""")
m("dx_calendar_shop", """The workshop calendar is shared with all staff read-only, and with Marcus and Priya
read-write.""")
m("dx_paperless_retention", """Paperless keeps everything forever except supermarket receipts, which are
deleted after 90 days by a workflow.""")
m("dx_alert_digest", """The 07:00 digest email lists: backup results, disk space, certificate expiry within
30 days, container restarts and any alerts silenced overnight.""")
m("dx_vpn_kids", """The kids' devices don't get VPN profiles. They only use the home network at home.""")
m("dx_car_tyres", """Car tyres were rotated at the last service; the fronts have about 4 mm left.""")
m("dx_solar_panels", """The solar system is 6.6 kW of panels with a 5 kW inverter, installed in 2022. Panels
get a hose-down each spring.""")
m("dx_shop_hours", """Shop hours: Tuesday to Friday 08:30 to 17:30, Saturday 08:00 to 14:00, closed Sunday
and Monday. The workshop takes no bookings on Saturday afternoons.""")

# ─── Queries ─────────────────────────────────────────────────────────────
Q = [
    # paraphrase: worded differently from the note, as a person would ask
    ("why did the nightly backups quietly stop working for almost three weeks?", "paraphrase", "bk_stopped"),
    ("what did I change so a failed backup can't go unnoticed again?", "paraphrase", "bk_stopped_fix"),
    ("when did I last practise restoring from backup and how long did it take?", "paraphrase", "bk_restore_test"),
    ("how much does keeping backups off-site cost each month?", "paraphrase", "bk_offsite_cost"),
    ("which drive in the NAS was failing and when was it replaced?", "paraphrase", "bk_nas_disk"),
    ("how is the shop's product list and customer data backed up?", "paraphrase", "bk_shop_pos_export"),
    ("why did the backup repository keep growing even after pruning?", "paraphrase", "bk_borg_compact"),
    ("what took the internet down at home that February evening?", "paraphrase", "dns_outage"),
    ("how did I make home name resolution survive a dead Raspberry Pi?", "paraphrase", "dns_outage_fix"),
    ("which networks at home are allowed to talk to which?", "paraphrase", "net_vlans"),
    ("why shouldn't the shop router be updated while the shop is open?", "paraphrase", "net_router_fw"),
    ("why were big uploads from the shop hanging while small ones worked?", "paraphrase", "net_mtu"),
    ("what closes the garage if someone forgets it at night?", "paraphrase", "ha_garage"),
    ("when does the water heater run during the day?", "paraphrase", "ha_hotwater"),
    ("why did the tank go cold after a smart home update in June?", "paraphrase", "ha_upgrade_break"),
    ("how did I fix the poor range of the wireless sensor network?", "paraphrase", "ha_zigbee"),
    ("what happens with the children's bedroom lights in the evening?", "paraphrase", "ha_kids_lights"),
    ("how do I upgrade the file sync server across two major versions?", "paraphrase", "nc_upgrade_28"),
    ("why weren't the cloud server's scheduled tasks running?", "paraphrase", "nc_cron"),
    ("which database version are we staying on for the document archive, and why?", "paraphrase", "pl_postgres_pin"),
    ("how do credit notes from the parts supplier get sorted?", "paraphrase", "pl_invoice_rule"),
    ("how does the media server use the graphics chip for video?", "paraphrase", "jf_transcode"),
    ("what do I need besides the dump to bring back the code host on new hardware?", "paraphrase", "gitea_backup"),
    ("why did the shop computer's alerts go off every night?", "paraphrase", "mon_false_alerts"),
    ("how hot does the home server get and what brought it down?", "paraphrase", "mon_temps"),
    ("what happens at the counter if the internet goes down?", "paraphrase", "shop_pos"),
    ("why does the receipt paper keep jamming?", "paraphrase", "shop_printer_paper"),
    ("why did the website sell bikes that were already sold in store?", "paraphrase", "shop_stock_sync_bug"),
    ("how did I stop the order emails going to junk?", "paraphrase", "shop_order_emails"),
    ("what's the process when an employee leaves the shop?", "paraphrase", "shop_staff_accounts"),
    ("why couldn't customers pay by card for a few minutes one Saturday in April?", "paraphrase", "shop_eftpos_outage"),
    ("what are the rules for charging electric bike batteries in the workshop?", "paraphrase", "shop_ebike_battery"),
    ("why didn't we use the supplier's live stock lookup on the site?", "paraphrase", "shop_wholesaler_api"),
    ("why don't I run a container orchestrator at home?", "paraphrase", "dec_no_k8s"),
    ("what should I keep on-site at the shop versus hosted?", "paraphrase", "dec_shop_cloud"),
    ("when is the car due for its next service and what did the mechanic flag?", "paraphrase", "car_service"),
    ("what lentil recipe do the kids like?", "paraphrase", "recipe_dal"),
    ("how much did the power bill drop after changing the water heating?", "paraphrase", "power_bill"),
    ("what's the order to bring services back after rebuilding the home server?", "paraphrase", "long_restore_runbook"),
    ("what went wrong across home and shop IT last year?", "paraphrase", "long_year_review"),
    ("did we ever switch the stock sync to the POS company's own integration?", "paraphrase", "shop_sync_plan_done"),
    ("did the document archive end up moving to the newer database?", "paraphrase", "pl_pg17_done"),
    ("what was the water heater schedule before the solar change?", "paraphrase", "ha_tariff_old"),
    ("why did the phone app fail to reach the smart home server on the home Wi-Fi?", "paraphrase", "err_dns_rebind"),
    ("why did checkout fail during the post-Christmas sale?", "paraphrase", "err_woo_429"),
    # identifier: the query carries an exact token from the note
    ("BORG_PASSCOMMAND", "identifier", "bk_stopped"),
    ("PHP_MEMORY_LIMIT nextcloud", "identifier", "nc_php_memory"),
    ("paperless-redis OOM", "identifier", "pl_redis_oom"),
    ("ha-garage-door-close automation", "identifier", "ha_garage"),
    ("NET::ERR_CERT_DATE_INVALID grafana", "identifier", "err_cert"),
    ("scanner error 0x80070005", "identifier", "err_smb"),
    ("sdb3 read-only", "identifier", "err_disk_sdb"),
    ("exit code 137 jellyfin", "identifier", "err_oom_jellyfin"),
    ("ERR_NAME_NOT_RESOLVED ha.home.arpa", "identifier", "err_dns_rebind"),
    ("198.51.100.40", "identifier", "shop_printer"),
    ("DiskWillFillIn24h", "identifier", "mon_disk_alert"),
    ("renderD128", "identifier", "jf_transcode"),
    ("pos-sync.northgate-cycles.example", "identifier", "dns_split"),
    ("51820/udp", "identifier", "net_wireguard"),
    ("zigbee2mqtt coordinator USB", "identifier", "ha_zigbee"),
    ("app.ini SECRET_KEY", "identifier", "gitea_backup"),
    ("maxmemory-policy", "identifier", "pl_redis_oom"),
    ("PHP_UPLOAD_LIMIT", "identifier", "nc_php_memory"),
    ("borg break-lock", "identifier", "err_borg_lock"),
    ("192.0.2.53", "identifier", "dns_setup"),
]


def main():
    out = os.path.join(HERE, "data")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "corpus.jsonl"), "w") as f:
        for k, t in M.items():
            f.write(json.dumps({"id": k, "content": t}) + "\n")
    qs = []
    for q, kind, target in Q:
        assert target in M, target
        qs.append({"q": q, "kind": kind, "target": target})
    with open(os.path.join(out, "queries.json"), "w") as f:
        json.dump(qs, f, indent=1)
    print(f"{len(M)} memories, {len(qs)} queries "
          f"({sum(q['kind'] == 'paraphrase' for q in qs)} paraphrase, "
          f"{sum(q['kind'] == 'identifier' for q in qs)} identifier)")


if __name__ == "__main__":
    main()
