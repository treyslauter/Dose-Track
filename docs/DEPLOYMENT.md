# DoseTrack deployment guide for hospital IT

This guide covers installing DoseTrack on the hospital's internal network. In this setup PACS feeds it dose
reports, staff sign in with their hospital (Active Directory) accounts, and nothing leaves the network.
It's written for the IT, PACS and information-security teams who will host it, and for the medical physicist
who owns it clinically.

---

## 1. What DoseTrack does, in one paragraph

CT scanners and fluoroscopy/angiography units write a **Radiation Dose Structured Report (RDSR)**, a small
DICOM object (10–500 KB) that records the dose from each exam. The modalities already send these to PACS.
**PACS forwards each RDSR to DoseTrack.** DoseTrack stores the dose data, tracks each patient's cumulative
dose, and alerts the radiation-safety team when a threshold is crossed. Once an hour DoseTrack also asks PACS
whether it missed anything and retrieves any gaps. Users reach it with a web browser on the hospital network.

```
 CT / fluoro / cath lab ──(existing DICOM store)──▶  PACS
                                                     │  1. auto-route rule: forward RDSRs (C-STORE, TLS port 2762)
                                                     ▼
                     ┌──────────────── DoseTrack server (one VM, intranet only) ───────────────┐
                     │  DICOM receiver  ◀── 2. hourly C-FIND/C-MOVE reconciliation with PACS    │
                     │  Web app (HTTPS via nginx :443)  ── PostgreSQL ── encrypted disk         │
                     └──────────────────────────────────────────────────────────────────────────┘
                          ▲  HTTPS (browser)            │ LDAPS :636            │ SMTP (internal relay)
                       Staff workstations          Active Directory        Radiation-safety inbox
```

No modality needs reconfiguring. PACS is the only DICOM sender.

---

## 2. Hardware

A single virtual machine is enough for a large health system. RDSRs are small: about 100,000 exams a year
come to roughly 5–10 GB of database and archive.

| | Minimum | Recommended (multi-site / 5+ years of history) |
|---|---|---|
| vCPU | 2 | 4 |
| RAM | 4 GB | 8–16 GB |
| Disk | 100 GB | 250 GB, on encrypted storage |
| Network | 1 Gb, static IP, DNS name (e.g. `dosetrack.hospital.local`) | same |
| Backup | Nightly to hospital backup system | plus a PostgreSQL WAL archive |

Put the VM on the server VLAN next to PACS. It needs no internet access.

## 3. Software

| Component | Version | Notes |
|---|---|---|
| OS | RHEL 9 / Rocky 9 / Ubuntu 22.04 or 24.04 LTS | hospital standard build, CIS-hardened image if available |
| Option A: Docker Engine + Compose | 24+ | simplest: `docker compose up -d` runs the app and PostgreSQL |
| Option B: Python | 3.10+ | install from the release archive into a venv, run with systemd (`deploy/dosetrack.service`) |
| PostgreSQL | 14+ | local to the VM or on the hospital's managed DB cluster |
| nginx | any current | HTTPS front end (`deploy/nginx-dosetrack.conf`) |
| Certificates | from the hospital's internal CA | one for HTTPS, one for DICOM-TLS (can be the same) |

Python dependencies are pinned in `pyproject.toml`. For an offline install, build a wheelhouse on a
connected machine (`pip download . -d wheels`), copy it across, and run `pip install --no-index -f wheels .`.

## 4. Network and firewall

All traffic stays inside the hospital network. Open only these flows:

| From | To | Port | Protocol | Purpose |
|---|---|---|---|---|
| PACS | DoseTrack | **2762** (or 11112 if PACS can't do TLS) | DICOM C-STORE | PACS forwards RDSRs |
| DoseTrack | PACS | PACS DICOM port (often 104) | DICOM C-FIND / C-MOVE | hourly reconciliation and back-loading |
| PACS | DoseTrack | same as row 1 | DICOM C-STORE | objects returned by C-MOVE |
| Workstations | DoseTrack | 443 | HTTPS | web interface |
| DoseTrack | Domain controllers | 636 | LDAPS | sign-on |
| DoseTrack | Mail relay | 25 / 587 | SMTP | alert e-mails |
| Admin jump host | DoseTrack | 22 | SSH | administration |

Block all outbound internet. DoseTrack needs none: it makes no telemetry, licence or update calls, and every
web asset (fonts, Chart.js) is served from the server itself. Air-gapped mode (`DOSETRACK_AIRGAP=true`, the
default) enforces this inside the program as well: any connection to an address that is not loopback, private
(10/8, 172.16/12, 192.168/16, fc00::/7) or link-local is refused before it leaves the server, logged, and shown
on **System → Health**. If an internal service sits on public address space, list it in
`DOSETRACK_EGRESS_ALLOW`. Use the internal mail relay for alerts; leave `DOSETRACK_WEBHOOK_URL` empty unless the
webhook is an internal server. Set `DOSETRACK_SCP_ALLOWED_AES` to the PACS AE title so the receiver refuses
any other sender. The nginx config also limits web access to internal address ranges.

## 5. Install

### Option A: Docker

```bash
sudo mkdir -p /opt/dosetrack && cd /opt/dosetrack
tar xzf dosetrack-v0.2.tar.gz
cp .env.example .env && chmod 600 .env       # fill in using deploy/dosetrack.env.example as the reference
docker compose up -d --build
docker compose exec app dosetrack create-user breakglass --role admin   # emergency local admin
```

### Option B: systemd

```bash
sudo useradd -r -s /sbin/nologin dosetrack
sudo mkdir -p /opt/dosetrack /var/lib/dosetrack /etc/dosetrack && sudo chown dosetrack /var/lib/dosetrack
cd /opt/dosetrack && tar xzf dosetrack-v0.2.tar.gz
python3 -m venv venv && venv/bin/pip install ".[postgres]"
sudo cp deploy/dosetrack.env.example /etc/dosetrack/dosetrack.env   # edit, then chmod 600
sudo -u postgres createuser -P dosetrack && sudo -u postgres createdb -O dosetrack dosetrack
sudo cp deploy/dosetrack.service /etc/systemd/system/ && sudo systemctl enable --now dosetrack
sudo cp deploy/nginx-dosetrack.conf /etc/nginx/conf.d/ && sudo systemctl reload nginx
sudo -u dosetrack env $(cat /etc/dosetrack/dosetrack.env | xargs) venv/bin/dosetrack create-user breakglass --role admin
```

Check that it's up: `curl -k https://dosetrack.hospital.local/api/v1/health` returns `{"status":"ok"}`.

## 6. PACS configuration (PACS administrator)

Every PACS has these features, though vendors call them different things (*auto-routing*, *forwarding rules*,
*DICOM routing*, *study distribution*).

### 6.1 Register DoseTrack as a DICOM node

| Field | Value |
|---|---|
| AE title | `DOSETRACK` |
| Host | DoseTrack's IP / DNS name |
| Port | `2762` (TLS) or `11112` |
| TLS | on, trusting the hospital CA (if PACS supports DICOM-TLS) |
| Allowed services | Storage SCP (we receive), and allow DoseTrack to Query/Retrieve (C-FIND, C-MOVE) |
| C-MOVE destination | allow `DOSETRACK` as a move destination (needed for reconciliation) |

### 6.2 Forwarding rule (the primary feed)

Create a rule that forwards **only dose reports**, matched on SOP Class UID:

| SOP Class UID | Name |
|---|---|
| `1.2.840.10008.5.1.4.1.1.88.67` | X-Ray Radiation Dose SR (all modern CT and fluoroscopy) |
| `1.2.840.10008.5.1.4.1.1.88.76` | Enhanced X-Ray Radiation Dose SR (newer units) |

If the PACS can't match on SOP Class, match on Modality = `SR` from CT/XA/RF sources. DoseTrack ignores
SRs that aren't dose reports and logs them as "ignored". Send on arrival, with retries on failure.
**No images are needed**, so this adds almost no load to PACS.

> Some older scanners don't produce an RDSR and only send a "dose screen" image. Those aren't captured yet
> (see the roadmap). List them during validation (§10) so the physicist knows which units are missing.

### 6.3 Reconciliation and back-loading (Query/Retrieve)

DoseTrack queries PACS every `DOSETRACK_PACS_POLL_MINUTES` (default 60), looking back
`DOSETRACK_PACS_LOOKBACK_HOURS` (default 48), and retrieves any RDSR it hasn't received. This covers PACS
downtime, routing-rule mistakes, and late "continued" reports. It only fetches SR objects, one day at a time,
so the load on PACS is light. Use C-MOVE (the default) or C-GET if PACS supports it, set with
`DOSETRACK_PACS_RETRIEVE`.

To back-load history once after go-live (run it out of hours, a month at a time):

```bash
dosetrack pacs-echo                                        # connectivity check
dosetrack pacs-query --from 2026-01-01 --to 2026-01-31     # repeat per month
```

Staff with the physicist role can also run a query for a date range from **System → PACS query/retrieve**.

## 7. DICOM-TLS

DICOM-TLS protects PHI in transit between PACS and DoseTrack (HIPAA §164.312(e)).

* Issue a server certificate for DoseTrack from the hospital CA, with the DNS name and IP in the SAN.
* Set `DOSETRACK_SCP_TLS_ENABLED=true`, along with `_CERT`, `_KEY` and `_CA`.
* TLS 1.2 or later only.
* For **mutual TLS**, where only PACS can connect, issue PACS a client certificate and set
  `DOSETRACK_SCP_TLS_REQUIRE_CLIENT_CERT=true`.
* If PACS speaks TLS for Query/Retrieve, set `DOSETRACK_PACS_TLS=true`. DoseTrack then verifies the PACS
  certificate against the CA.
* Once PACS sends over TLS, turn the plain listener off with `DOSETRACK_SCP_PLAIN_ENABLED=false`. Where a PACS
  can't do DICOM-TLS, keep the plain port open to the PACS IP only, and record that as an accepted risk
  (an internal VLAN plus a host firewall is the usual compensating control).

## 8. Sign-on with Active Directory

1. Create a service account (e.g. `svc-dosetrack`) with read-only directory access and a non-expiring,
   vaulted password.
2. Create three security groups and add staff to them:
   * `DoseTrack-Viewers`: read-only (radiologists, technologist leads, quality staff)
   * `DoseTrack-Physicists`: acknowledge alerts, edit rules and protocols, upload, run PACS queries
   * `DoseTrack-Admins`: all of the above, plus user administration
3. Fill in the `DOSETRACK_LDAP_*` settings (see `deploy/dosetrack.env.example`). Use `ldaps://` (port 636)
   with the hospital CA. Nested groups are resolved.
4. Users sign in with their normal hospital username and password. The password is checked against AD and
   never stored. Each sign-in re-reads the user's role from their group, so removing someone from the group,
   or disabling their AD account, removes their access.
5. Keep one local **break-glass admin** (`create-user ... --role admin`) with its password in the IT vault, for
   use if AD is down. Set `DOSETRACK_ALLOW_LOCAL_LOGIN=false` if policy forbids local accounts.

SAML/OIDC single sign-on (Entra ID, Okta, Ping) is on the roadmap. AD over LDAPS works with every
hospital directory today.

## 9. HIPAA safeguards

| HIPAA Security Rule | How it's met | Owner |
|---|---|---|
| §164.312(a)(1) Access control: unique user IDs | AD accounts; roles from AD groups; no shared logins | DoseTrack + IT |
| §164.312(a)(2)(iii) Automatic logoff | Session ends after `SESSION_IDLE_TIMEOUT_MIN` (15 recommended), maximum 8 h | DoseTrack |
| §164.312(a)(2)(iv) Encryption at rest | Encrypted volume (LUKS / VMware VM encryption / SAN encryption) for DB and `/var/lib/dosetrack` | IT |
| §164.312(b) Audit controls | Audit log of sign-ins (including failures), patient and study views, exports, alert actions, rule, protocol and user changes (System page); ship nginx and app logs to the SIEM | DoseTrack + IT |
| §164.312(c) Integrity | Every received DICOM object archived; duplicate and merge handling; database constraints; backups | DoseTrack + IT |
| §164.312(d) Person or entity authentication | AD password (plus MFA if enforced at the directory); lockout after 5 failures; API keys stored as hashes | DoseTrack + IT |
| §164.312(e) Transmission security | HTTPS (TLS 1.2+) for the web; DICOM-TLS for PACS; LDAPS; internal SMTP relay | DoseTrack + IT |
| §164.308(a)(1) Risk analysis | Include DoseTrack in the hospital risk register before go-live | InfoSec |
| §164.308(a)(7) Contingency plan | Nightly backups plus a restore test; PACS reconciliation back-fills after outages | IT |
| §164.310 Physical safeguards | Hospital data centre | IT |
| Minimum necessary | Viewer role for most users; notifications contain no PHI by default (`NOTIFY_INCLUDE_PHI=false`) | Physicist |
| Business associate agreements | Not needed: hosted on-premises, no vendor or cloud handles PHI | Compliance |

Also built in: CSRF protection, browser security headers (CSP, X-Frame-Options, no-store caching of PHI pages),
HSTS when served over HTTPS, and parameterised database queries.

## 10. Validation before clinical use

1. **Connectivity:** `dosetrack pacs-echo` returns OK. A test RDSR forwarded from PACS appears under
   **System → Ingest log**.
2. **Coverage:** for one week, compare the CT and fluoroscopy exam count in RIS/PACS with the studies in
   DoseTrack, scanner by scanner. Any scanner with zero studies either produces no RDSR or isn't routed.
3. **Accuracy:** for 5 exams per scanner, compare the DoseTrack values (Ka,r, KAP, fluoro time, CTDIvol, DLP)
   with the modality's dose page or PACS dose screen. They should match to the displayed precision.
4. **Alerts:** a physicist reviews the alert-rule thresholds against local policy and signs them off. Send a
   known high-dose case and confirm the alert and the e-mail.
5. **Protocols:** review the **Protocols** queue so every scanner's protocol names are grouped. New names
   appear there automatically.
6. **Skin dose maps:** for 2–3 fluoroscopy rooms, a physicist checks the skin dose map against a known
   case (for example a simple fixed-angle phantom exposure measured with a dosimeter or Gafchromic film).
   Confirm the table-position direction on each vendor: if the hot spot moves the wrong way along the
   patient, report it so the room's table sign can be set. Adjust backscatter and table transmission if your
   measurements differ from the defaults (1.3 and 0.8).
7. **SSDE:** for 5 CT exams per scanner, compare DoseTrack's patient diameter with the scanner's or PACS
   viewer's measurement.
8. **Image noise:** for 3 exams per CT scanner, draw a large soft-tissue ROI (liver or brain) on the same
   slices DoseTrack sampled and compare the standard deviation with DoseTrack's series noise. Expect the
   same order of magnitude (the global-noise method uses the mode of small-kernel SDs, so it reads a little
   lower than a single large ROI). Scan a uniform water phantom once to confirm.
9. **CMS1074:** a physicist reviews the CT category of each standard protocol with the radiologists, enters
   the official expected diameters if available, and spot-checks 10 exams against the translation
   software's output if your hospital uses it.
10. **Letters:** radiology, physics, nursing and risk management approve the letter wording and the
   follow-up process before any letter goes to a patient.
11. **Fleet and drift:** after 8–10 weeks of data, a physicist reviews the scanner comparison and the first drift
    signals, sets which signals go to e-mail/webhook, and agrees with the lead technologists how protocol
    changes get logged in the change log (so drift charts show them).
12. **Security:** InfoSec runs a vulnerability scan and checks AD group access, idle timeout and audit entries.
13. **Restore test:** restore last night's backup onto a test VM and sign in.

## 11. Operations

* **Backups:** PostgreSQL: `pg_dump -Fc dosetrack` nightly. SQLite: `dosetrack backup` nightly (online copy to
  `DOSETRACK_BACKUP_DIR`, keeps 14). Back up `/var/lib/dosetrack` (the RDSR archive) too. Keep them as long as
  hospital policy requires for dose records. The health check warns when the newest backup is over 26 h old.
* **Monitoring:** **System → Health** runs every check every 15 minutes: database integrity, disk space, DICOM
  receiver, parse failures, scanners that have gone quiet, PACS reconciliation, backups, certificate expiry,
  air-gapped mode, self-test, mail relay, LDAP, background jobs. When a check gets worse it e-mails the internal
  relay (no patient data) and physicists see a banner. `dosetrack health` gives the same result on the command
  line (exit code 0 ok, 1 warning, 2 failure) for the hospital's own monitoring. `GET /api/v1/health` still works.
* **Self-test:** synthetic CT and fluoroscopy dose reports run through parsing, dose calculations, alerts,
  de-identification, the web templates and the air-gap guard in a throw-away database. It runs the first time a
  new version starts, after every update, and on demand (**Run self-test**, or `dosetrack selftest`).
* **Updates (offline, signed):** updates arrive as a `.dtupdate` file, never pulled from the internet.
  1. Once: install the developer's public key at `DOSETRACK_UPDATE_TRUSTED_KEYS` (get it in person or over a
     channel you trust, and compare the key id shown on System → Health with the one the developer reads out).
  2. Copy the package to the server. `dosetrack update verify FILE` checks the Ed25519 signature against the
     trusted key(s), every file's SHA-256 and that nothing extra is in the package, and refuses downgrades.
  3. `dosetrack update install FILE` verifies again, backs up the SQLite database (`pre-update-...`), installs
     with `pip --no-index` from the package's own wheels only, runs `dosetrack init` and the self-test.
  4. Restart the service. To roll back: restore the pre-update backup and install the previous package with
     `--allow-downgrade`.
  The developer builds packages with `dosetrack update keygen` (once; the private key stays offline) and
  `python -m pip wheel . -w wheelhouse && dosetrack update build --key KEY --wheel wheelhouse/dosetrack-X.whl
  --wheelhouse wheelhouse --out dosetrack-X.dtupdate`.
* **Getting help without remote access:** **System → Health → Download diagnostic bundle** (or
  `dosetrack diag-bundle`) makes a de-identified zip: versions, settings without secrets, health and self-test
  results, database statistics, ingest/PACS/audit logs and the application log. Patient names, IDs, accession
  numbers, UIDs, staff names and e-mail addresses are replaced by tokens keyed on the database row; all dates move
  back by the same random number of weeks (times and weekdays kept); host names are hidden unless ticked.
  Failed dose reports can be added, de-identified with the DICOM PS3.15 Basic Profile. `MANIFEST.json` lists
  every file with its SHA-256 for review before sending. Only the site can resolve a token
  (`dosetrack diag-lookup PT-...`): the key stays in `data/diag.key`, which must be backed up but never sent.
* **Outside oversight:** **Download summary** (or `dosetrack summary-export --month 2026-11`) gives one month of
  aggregate numbers only (counts under 11 suppressed, statistics need 5 exams) for a consulting physicist.
* **Logs:** the app logs to journald or Docker and to `data/logs/dosetrack.log` (rotated). nginx access logs go
  to the SIEM.
* **Downtime:** if DoseTrack is down, PACS queues or retries the forwards. When it returns, reconciliation
  retrieves anything missed in the last 48 hours. Run `pacs-query` for longer outages.

> **Upgrading:** v0.3 only adds tables and columns, which DoseTrack adds automatically at start-up. After
> upgrading run `dosetrack init` (new rules, letter templates, Leapfrog exam groups) and `dosetrack recompute`
> (skin dose maps and SSDE for stored studies). Changes beyond added columns will need Alembic migrations.

## 12. CT images for patient size (SSDE), image noise and CMS1074

Many scanners put the water-equivalent diameter in the RDSR. Image noise, which CMS1074 and the noise
reference levels need, can only be measured on images. DoseTrack pulls a small sample: by default 5 slices
from each of the 3 largest diagnostic axial series of an exam (scouts, dose screens, reformats and
bolus-tracking series are skipped), about 15 images per exam:

* **Pull (recommended):** set `DOSETRACK_PACS_FETCH_WED_IMAGES=true`. After each hourly PACS poll DoseTrack
  asks PACS for sample slices of each recent CT exam that has no size or noise yet. With
  C-MOVE, also set `DOSETRACK_WED_FROM_IMAGES=true` so the receiver accepts CT images.
  `dosetrack wed-fetch --days 30` back-fills.
* **Push:** add a PACS rule that forwards one series of each CT exam (often the dose-relevant axial series)
  to DoseTrack, with `DOSETRACK_WED_FROM_IMAGES=true`. This costs more network traffic.

Axial slices are used only to measure the diameter and noise and are not stored. A reduced 8-bit picture of the
localizer (topogram / scout) is kept in the database for `DOSETRACK_LOCALIZER_KEEP_DAYS` (default 90, 0 = as long
as the study), so the scan range is shown on the patient's own topogram; allow about 0.2-0.5 MB per CT exam. It is
patient data: include it in your data inventory. `DOSETRACK_KEEP_LOCALIZERS=false` turns it off and deletes the
pictures already kept. A localizer whose header says patient details are burned into the image is not kept.

Set
`DOSETRACK_IQ_IMAGES_PER_SERIES=1` and `DOSETRACK_IQ_MAX_SERIES=1` for size only (one slice per exam). The image traffic stays inside the
hospital network like the dose reports.


## Remote consulting physicist (v0.17)

Use the hospital's existing remote access. Do not publish the DoseTrack web port to the internet.
1. Give the consultant a VPN or virtual desktop account through the usual third-party access process (BAA in place).
2. Create the DoseTrack account: add them to the AD group in `DOSETRACK_LDAP_GROUP_CONSULTANT`, or create a local
   user with role `consultant`. Set an access end date on the Users page.
3. Set `DOSETRACK_CONSULTANT_NETWORKS` to the VPN address pool, for example `10.8.0.0/16`. If nginx runs on another
   host or in another container, set `DOSETRACK_TRUSTED_PROXIES` to its address.
4. Optional: under account menu → Consultant access, switch on the de-identified digest, choose daily or weekly, and
   enter the consultant's address. Check the preview first. Mail goes through `DOSETRACK_SMTP_HOST`, so the hospital's
   mail rules apply. To forbid the digest outright, set `DOSETRACK_CONSULT_DIGEST_ALLOWED=false`.
5. Review consultant activity (sign-ins and every page opened) and every digest sent on the same page.

## Units that send no dose report (v0.16)

* Install the OCR engine on the DoseTrack server if any unit sends only a dose screen:
  `sudo apt install tesseract-ocr tesseract-ocr-eng` (the Docker image includes it). It runs locally; nothing is sent
  anywhere.
* The hourly PACS query handles these units automatically: exams with no dose report after
  `DOSETRACK_FALLBACK_WAIT_HOURS` get the first and last CT image of each series (headers only) and any dose screen
  series pulled once. With C-MOVE, the PACS must be allowed to send CT Image and Secondary Capture objects to
  DoseTrack's AE title.
* Dose screen pictures are kept in `data/screens/` (mode 700), deleted when a
  physicist confirms the values or after `DOSETRACK_SCREEN_KEEP_DAYS`. They are not in backups or diagnostic bundles.
