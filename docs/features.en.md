# Feature guide (English outline)

The full feature guide is written in Chinese: [features.md](features.md). This page translates its
section headings and adds a sentence or two per area, enough to tell whether a feature exists and
where its limits are. Parameters, API behaviour and the long edge cases stay in the Chinese page.

> Back to [README](../README.en.md) · Related: [Deployment](deployment.md) · [Configuration](configuration.md)

## Virtual machines (QEMU / KVM)

Four-step create wizard (VMID, OS, disks and NICs, cloud-init) for blank VMs, clones and cloud images. Custom-deploy cloning lets you set a target system disk size (empty keeps the template size; cloning only grows, and sizes below the template are blocked), with the resize result reported through `disk_note` / `disk_ok` in the toast and result card.
Power on/off (graceful shutdown with a forced-stop fallback), reboot, suspend, delete; live changes to
CPU, memory, name, tags, autostart and protection; disk resize, disk move, cross-node migration.
Batch operations run per VM and report each result, and failed items can be retried on their own.
Guest password reset prefers the Guest Agent and falls back to `cipassword` plus a regenerated config
drive. Import from OVF / OVA, export to VMDK / QCOW2 / RAW / OVA (powered-off VMs only), and OS
reinstall via cloud-init that keeps VMID, MAC, CPU and disk topology. Quick deploy can add several
extra disks (or container mount points) in one batch, each with its own size, storage and format or
mount point, with per-disk validation and a per-disk result in both the batch dialog and the creation
result card.

## LXC containers

A separate page set, because containers are a separate PVE API. Three-step wizard, with templates taken
from storages that carry `vztmpl` content. Lifecycle, snapshots (disk only, no memory state), full
clones only (PVE has no linked clones for containers), migration, console, rootfs and mount point
resize, extra mount points, storage moves, NIC add/remove. Root password reset goes through `pct exec`
over the managed host's SSH, since containers have no Guest Agent.

## cloud-init template pipeline

Builds a template from a cloud image step by step, waiting for each PVE task: create the VM (importing
the disk via `import-from`, since PVE 9.2 removed `importdisk`), set boot order and cloud-init drive,
resize if asked, then convert to template. A failed step deletes the temporary VM. Deploying from a
template injects hostname, SSH keys and IP. The image suffix must match the real format: PVE only parses
`.qcow2` / `.raw` / `.vmdk` / `.vdi` / `.vpc` / `.qed` and copies anything else as a raw disk, which
produces templates that will not boot. Uploads correct the suffix from the file magic; images pulled by
PVE itself do not get that check.

## Nodes and multiple PVE connections

One panel can hold many Proxmox hosts: nodes, VMs, containers, storages, tasks and global search are
aggregated across connections, with each row labelled by its connection. Same-named nodes on two hosts
stay separate. Connections can carry a region tag, and the top bar narrows the page to one cluster.
Connections can be added by hand or through batch connect, which generates a one-shot command to run as
root on the PVE node. Permissions follow the connection: the built-in `region_admin` only sees and
manages resources inside assigned regions, and per-user node visibility rules are enforced in the
backend.

## Storage

Per-node capacity and usage, browsing `images` / `iso` / `import` / `vztmpl` / `backup` / `snippets`,
upload and delete, or handing a URL to PVE to download without proxying bytes through the panel.
Uploads are checked against the file magic first: a qcow2 in an `iso` directory is rejected with the
two ways to fix it, and `import` rewrites the suffix to `.qcow2`. Users only see volumes they own;
shared ISOs and container templates are unaffected.

## Networking and firewall (bridge / bond / VLAN)

Node-level bridge, bond and VLAN changes sit in a pending state until you apply them, matching PVE, so a
broken bridge does not cut the node off immediately. The network page is a cross-node read-only summary
plus IP address pools; edits happen on the node's own tab.

The firewall wraps the native PVE firewall, so rules are the same data the PVE UI and `pve-firewall`
see. Three scopes (cluster / node / guest), inbound and outbound rules, protocols, ports, source and
destination matching, PVE macros, interface pinning, logging and ordering. Security groups are
cluster-level rule sets, IP sets hold reusable ranges, and rule templates can be applied to many guests
at once with per-guest results. Permissions split into `firewall.view`, `firewall.manage` (guests you
own) and `firewall.cluster` (cluster level and security groups, admin by default). IP pools are a
subnet plus allocatable range plus bridge, with used addresses scanned from static guest config; they do
not need DHCP or SDN.

## Tunnels (frp)

The page is split into two tabs: **frps servers** owns the infrastructure, **frpc client** shows
processes and rules.

The servers tab holds any number of frps entries (name, address, port, public address, token). The list
shows each server's running state and rule count, and each can be started, stopped, edited or removed
on its own — every server gets its own frpc process with separate config, log and PID. Tokens are never
echoed back; leaving the field empty keeps the stored one. Advanced options hold the subdomain suffix
(`subdomainHost` on frps) and the HTTP / HTTPS ports (`vhostHTTPPort` / `vhostHTTPSPort`; blank or 0
disables them), used for subdomain rules and for building public URLs of HTTP / HTTPS rules; the list
and dialog warn when the ports are missing.

The client tab maps a guest `IP:port` to a public port on one of those servers, and every rule picks
its server, so the same port may be used on two different servers. The range defaults to 40000-50000
and is configurable for provider-side restrictions, while 22 / 80 / 443 / 7000 / 7001 / 8006 are always
blocked. A background job restarts those frpc processes when they die. Each rule can be paused on its
own: a paused rule stays in the list and keeps its public port reserved, but is left out of the frpc
config until resumed (which re-renders and restarts only the server it belongs to). Pausing is a user
intent — only the owner or an administrator can change it back — and is shown separately from the
automatic stale state. Both directions are audited. Users can only map their own
guests, targets must pass a CIDR allowlist, and loopback, reserved and panel addresses are always
refused. Rules left behind after a guest changes owner are marked stale.

The per-server frps monitor compares panel rules with proxies actually online: proxies present on
frps but absent from the panel are marked unregistered. The "Register proxy" button in the proxies
panel header and inline "Register" entries on unregistered rows open the registration dialog (same
validation as creating a rule), pinned to the monitored server with owner / rule name / public port
prefilled where derivable; fill in the internal IP and local port for the real service. Administrators
can create the rule under the owner parsed from the proxy name, and rules plus monitor details refresh
after saving.

Registering a proxy from the frps monitor lets you choose a takeover mode; the new / edit rule dialog
on the client rules page is always panel takeover and offers no "Record only". **Panel frpc
takeover** writes the rule into the frpc configuration and reloads that server automatically: TCP
requires the internal target, local port and public port, and reserves the public port; HTTP / HTTPS
require the internal target, local port and a domain (no public port is reserved) and render as frpc's
`customDomains` or `subdomain`, with HTTPS routed by SNI through frps while the internal service must
still serve TLS itself. **Record only** just keeps the rule in the panel (proxy type, the proxy name
shown on frps, optional target and port / domain): it never touches the frpc configuration, does not
restart frpc, does not reserve a public port or domain, bypasses the target allowlist and port range.
Proxy types other than TCP / HTTP / HTTPS default to and lock "Record only" during registration with an
explanation. Record-only rules only serve to tag proxies in the frps monitoring page as "registered" and do not appear in the tunnel rules list. Monitoring labels record-only proxies "registered" and panel-takeover proxies "panel rule". A record-only row offers "Switch to panel takeover", which opens an upgrade dialog; after filling in the target and port (or domain for HTTP / HTTPS, 422 otherwise) and saving, the rule moves into the tunnel rules list. Pausing, resuming or deleting a record-only rule does not reload frpc, but the rule still maps to its frps proxy name and stays shown as registered in monitoring.

HTTP / HTTPS domain permissions and uniqueness: ordinary users can only enter a single subdomain under
the server's `subdomainHost` (without that suffix subdomains cannot be used), while `customDomains` is
administrators-only and the two are mutually exclusive within one rule. Uniqueness is judged by
"server + type + domain", so the same domain may serve both HTTP and HTTPS; paused takeover rules keep
their domain reserved while record-only rules do not; ordinary users cannot change custom domains set
by an administrator but may save the rule with them unchanged. Configuration drift checks and alerts
match same-named online proxies on frps by type and target (TCP port / HTTP(S) domain).

Every takeover rule in the list has an edit entry opening a dialog where the name, proxy type (TCP /
HTTP / HTTPS in any direction), internal target and port, domain and server can be changed. Switching
the type drops fields that no longer apply (TCP → HTTP / HTTPS clears the public port; HTTP / HTTPS →
TCP requires a public port again) and saving re-renders and reloads the affected frpc with the new
type. While editing, the policy snapshot excludes the rule's own reserved public port so it is not
reported as a conflict with itself. HTTP rules only listen on the public HTTP port: if a browser
auto-upgrades the domain to HTTPS the TLS handshake fails, and the dialog hints to open an explicit
`http://` URL or switch the rule to HTTPS (the internal service must serve TLS).

## SSH login security and fail2ban

Reads the SSH log of the host running the panel (other cluster hosts are not readable, and the page says
where the data came from), falling back from `/var/log/secure` to `/var/log/auth.log` to `journalctl`.
Only real authentication failures are counted, deduplicated by sshd PID, so health checks and port scans
do not inflate the numbers. Block, trust or ignore a source IP in one click; fail2ban jails, ban counts
and manual bans are on the page, and custom policy only writes the panel's own
`jail.d/panel-<jail>.local`. Alerts go out through the existing Feishu and mail channels, including
recovery notices. Managed hosts extend the same features to remote machines over SSH, with host key
verification on first connect.

## Security baseline and port inspection

One architecture for both: the target can be the panel host (reading system files directly) or a managed
host (running one read-only command over SSH). The same judgement logic runs in both cases. The baseline
covers seven categories (SSH config, password policy, firewall, time sync, account security, key kernel
parameters) and scores A to D by severity, skipping checks it cannot perform rather than penalising
them. One-click hardening writes only panel-named files, validates with `sshd -t` and by re-reading
`/proc`, and rolls back on failure; items that can lock you out are left to manual confirmation. Port
inspection uses `ss -tulpn` (or `netstat`), flags non-loopback listeners as exposed, raises severity when
no firewall is active, and applies reverse-shell heuristics. It is a heuristic, not an antivirus: every
hit names the rule it matched and the panel never kills processes.

## Incident response

Isolate a suspicious VM in a deliberate order: evidence snapshot, then network cut, then shutdown, then
protection flag. Each step runs and reports separately; a failed snapshot does not block the network
cut but is marked red. The network cut sets `link_down=1` per NIC while preserving `bridge`, `tag` and
`macaddr`. Backup delete protection registers backup volumes, sets PVE's `protected` flag where
possible, and refuses deletions through the panel, so ransomware with an admin session still has to
clear protection first.

> Limits: true immutability (WORM) needs the storage side (PBS retention, S3 Object Lock, read-only
> mounts). Snapshots are crash-consistent disk copies without memory. `link_down` does not cover PCI
> passthrough or SR-IOV NICs. PVE exposes no storage checksums, so backup fingerprints hash
> `volid|size|ctime`: they detect deletion and replacement, not silent bit rot.

## AI assistant

Feeds existing inspection data (baseline, ports and processes, login audit, alerts, change history,
metrics) to a model to explain what to fix first. It is a conversation, not a one-shot summary: pick a
target, the model reads platform data and optionally runs read-only commands on the host, then writes a
report where every conclusion carries a `source_ref` back to the original check. Targets must be running,
safely managed, with a working Guest Agent and cloud-init; excluded targets are listed with reasons.

Read-only is the default. Tools are parameterised command templates, not a free-form shell: arguments
are regex and path allowlisted, no sudo, no `;`, `&&`, `||`, redirects or command substitution, plus a
denylist for sensitive files. Commands that change the system are shown and approved one by one, and
destructive patterns are blocked even if approved. An in-browser SSH terminal shares the same screen, so
your commands and the model's appear in order. Every run records model, steps, tokens and each tool call,
exportable as CSV.

## Monitoring and alerting

Totals and distribution for VMs, CPU / memory / storage rings, node overview, recent tasks, top 8 by
usage. Node and guest metrics stream over `/ws/metrics` (one connection per tab, auto-reconnect with
polling fallback); guest state and lock changes invalidate list and detail queries automatically. Disk
capacity is extrapolated linearly from root filesystem history to give daily growth and days-to-full,
and both nodes and guests get RRD charts. Alert rules take thresholds and durations, and notifications go
to mail, Feishu group bots, generic webhooks and in-app messages, with per-source muting.

Rules can narrow that further: each rule carries a severity (derived from metric and threshold when left
empty) and tri-state switches (inherit / send / off) for Feishu, mail and webhooks. Rules can only turn
things off, never force them on — the admin's per-source muting and the account-level channel switches
always win, and "send" only bypasses severity routing; in-app messages are unaffected. The channels page
lets each account mute channels per severity (all on by default) and lets an admin switch rule-level
overrides off as a rollback, keeping the saved configuration. A rule can also carry a silence deadline or
maintenance window: checks keep running, but nothing is sent or recorded, and the first alert after the
window goes out as usual. Message templates can be saved per language, referenced by rules, overridden
field by field and previewed against the current rule.

Template tabs resolve in layers: metric exception → resource domain → source family → built-in copy →
fallback.
A specific metric wins first; otherwise the alert uses its resource domain (the same four groups as the
push switches: availability / performance / capacity / backup freshness), while non-metric sources such
as port and SSH alerts use the security, backup & platform, or quota & root-cause family. When none of
those tabs is written, the category's built-in copy is sent — the same text the template page previews —
and only metrics without built-in copy fall back to the generic "*" tab. Recovery
notifications are their own layer and only fall back to the alert template when left empty. Named
templates can carry scope tags for filtering and hints only — reuse is never blocked. The library
supports one-click creation from the current category, duplication, inline preview and enable/disable;
disabling only hides an entry from the rule picker, and rules already referencing it keep using the
saved copy.

Resource alerts are split into four independently mutable groups under their master switch:
availability (offline / agent / PVE connection / disk health), performance (CPU / memory / swap / load /
network / I/O), capacity (disk / root filesystem / storage pool / forecast) and backup freshness (failed /
overdue backups). Muting one group only narrows that group's delivery, history and open items.

## Task queue and in-app notifications

Tasks aggregate across connections, show the raw PVE log, can be stopped while running and cleared
afterwards; ownership is checked on every call, so knowing a UPID is not enough. In-app notifications
cover resource alerts, first login from a new IP, certificates about to expire, reinstalls and new panel
versions; clearing them is audited.

## Feishu bot

Operates VMs from a Feishu group: list, status, power on, create, snapshot, snapshot list, rollback,
backup. Shutdown, reboot and rollback send a card and wait for confirmation. Callbacks are checked by
signature and verification token, deduplicated by `event_id`, and moved to the background if they take
longer than three seconds.

## Command palette and global search

`Ctrl / ⌘ + K` opens a palette that is half navigation (filtered by language, permissions and entry
switches) and half resource search (VMs, nodes, storages, users in parallel, 200 ms debounce).

## Snapshots, backup and restore

Create snapshots with or without memory, roll back, delete, and see snapshots across VMs in one table.
Back up now in snapshot / suspend / stop mode, browse backup volumes, restore to a chosen VMID, delete,
and create scheduled PVE backup jobs. Registered backups are protected from panel-side deletion and
fingerprinted (`volid|size|ctime`) on a schedule, with alerts when they vanish or change.

## PBS backup server (optional)

Once PBS is registered as a storage in PVE, the storage page shows its badge, last backup, archive count
and verification state with no configuration. Deeper detail (repository usage, GC schedule, node load,
tasks, disk health) needs a read-only token registered per connection, and the panel only ever sends
GET. Prune, GC, verify and sync stay in the PBS console.

## VNC console

noVNC in the browser with auto-reconnect, fullscreen and Ctrl+Alt+Del. The backend proxies the WebSocket,
so PVE's own web interface never has to be exposed.

## Login and action audit

Host login audit parses `last` / `lastb` for account, terminal, source IP, time and result, plus boot
records and `sudo` / `su` escalation from auth.log. Events are merged into `audit_log` per-host with a
cursor every five minutes, idempotently, next to the panel's own actions. VM-internal login logs are not
readable, but VM IPs are matched against host logins. Panel writes, including failures, record user,
action, target, result, detail and source IP; a user with `audit.view` sees only their own records, and
reading the audit log is itself audited.

## Certificates (ACME / multi-cloud / PVE nodes)

Tencent Cloud, Alibaba Cloud and Huawei Cloud free certificates, your own ACME account (Let's Encrypt,
ZeroSSL, Google Trust Services, SSL.com, Actalis, Buypass, with wildcard, multi-domain, IP and EAB
support) and manual uploads. DNS-01 covers DNSPod, Alibaba, Huawei, Cloudflare, GoDaddy, Route 53,
Namecheap and Volcano Engine. Renewal is automatic and deploys to a local directory, a remote server over
SSH, a PVE VM (Guest Agent), an LXC container, the PVE node's own 8006 certificate, or a cloud load
balancer / CDN. Expiry warnings fire at 30 / 14 / 7 / 3 days; certificates can be revoked and exported as
PEM (zip) or PFX.

## Multi-user RBAC and quotas

| Built-in role | What it can do |
|---|---|
| `admin` | everything, including users, connection settings, deleting VMs and cluster-level firewall |
| `operator` | create, power, console, snapshot, backup, clone, reconfigure, and delete owned VMs/containers; firewall is read-only; no user management, connection settings or cluster firewall. Host-level capabilities such as SSH, ports, baseline and AI are not granted by default and must be added through a custom role |
| `viewer` | read only |
| `region_admin` | everything, but only inside assigned regions |

Node and storage inventories are shared read-only data for roles with `node.view` / `storage.view` (the create wizard needs them); the platform-wide capacity forecast at `/api/dashboard/capacity` is management-only.

Custom roles are built from a permission catalog; `admin` cannot be edited or deleted. Registration is off
by default and can be invite-based, code-based or self-service, with optional admin approval and preset
role and quotas. Quotas work in two layers (user, then role default) across VM and container counts,
cores, memory and disk, plus per-guest caps and snapshot limits, and are enforced on reconfiguration,
disk growth and snapshots as well as on creation. Users only see their own usage; platform-wide usage is
admin-only.

## Account security: 2FA, sessions and API tokens

The personal centre covers profile, password, two-factor auth, API tokens, login devices and effective
permissions. TOTP gives eight single-use recovery codes, and `TOTP_REQUIRED_ROLES` can force a role to
enrol. Trusted devices skip the second factor for seven days. Sessions can be revoked one by one or all
at once, password changes invalidate other devices, and a per-user session cap evicts the oldest.
Personal API tokens last at most 365 days, never expire-less, are shown once, and are created or revoked
from a browser session with confirmation.

## Panel maintenance (updates, jobs, branding, entry switches)

Check for updates in settings, skip a version, or change the release repository; updating swaps code
according to install type (tarball or git) and then runs `deploy.sh`, returning immediately with progress
in the log. Background jobs lists every scheduled task (inspections, alerts, certificate renewal,
ownership reconciliation, cleanup, frp supervision, version checks) with per-job toggles and manual runs.
Branding covers site name, subtitle, ICP number, logo and login background. Entry switches hide sidebar
entries together with menus, the palette and direct URLs, but the API still authorises independently;
system settings can never be hidden.
