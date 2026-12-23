# One Physics DoseTrack

One Physics DoseTrack is the One Physics edition of DoseTrack. It started as an identical copy of DoseTrack v0.16.2 (21 Dec 2026) and is now versioned and released on its own. Set `DOSETRACK_BRAND_NAME` to change the name shown in the app.

Radiation dose monitoring for **fluoroscopy / interventional** and **CT**, built on DICOM
Radiation Dose Structured Reports (RDSR). It receives dose reports straight from modalities or PACS,
stores every irradiation event, tracks each patient's cumulative dose, and raises alerts against
NCRP 168, The Joint Commission and AAPM thresholds, in the same space as Radimetrics, Imalogix and OpenREM.

> **Status: v0.6, working prototype.** For hospital installation see **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)**. It is not a cleared medical device. Validate it against your
> own modalities and get your physicist's sign-off before you rely on it clinically.

## What it does

| Area | Capability |
|---|---|
| **Capture** | Designed to be fed by **PACS**: a PACS forwarding rule pushes RDSRs to the DICOM receiver (C-STORE, optional AE allow-list), and an hourly **PACS query/retrieve** (C-FIND + C-MOVE/C-GET) fetches anything missed and back-loads history. Also web upload, folder import, REST upload |
| **Protocol standardisation** | Every scanner's protocol/study names are normalised (abbreviations, contrast wording, word order) and matched to a list of 63 standard CT and fluoro exams (ACR DIR / RadLex Playbook style). High-confidence matches apply automatically; the rest go to a review queue with bulk approve / map / ignore. Analytics roll up by standard protocol and break down by scanner, with reference-level (DRL) comparison; alert rules can be protocol-specific |
| **Parsing** | X-Ray Radiation Dose SR (TID 10001/10011), Enhanced RDSR, and Enhanced/Comprehensive SR that carry the dose template. Generic SR-tree walker, vendor unit normalisation (`Gy.m2`, `Gym2`, `dGy.cm2`, `mGy`, `mGycm`…), biplane support |
| **Data integrity** | Duplicate detection by SOP Instance UID, merging of partial or continued reports by Irradiation Event UID, raw-object archive, full ingest log |
| **Peak skin dose** | Skin dose map for every fluoroscopy study: each irradiation event's beam (gantry angles, source-to-isocenter distance, table position, field size from KAP ÷ Ka,r) is projected onto an elliptical-cylinder phantom scaled to patient weight (head phantom for neuro cases), with inverse-square, backscatter, tissue/air and table corrections. Heat map on the study page, peak location, completeness of the geometry, PSD alert rules (3 Gy, cumulative 15 Gy / 12 months) |
| **Patient size and SSDE** | Water-equivalent or effective diameter from the RDSR when the scanner reports it; otherwise measured on one axial CT slice (AAPM Report 220) forwarded by PACS or pulled on demand with C-GET/C-MOVE (pixels discarded after measuring). SSDE per series with AAPM Report 204/220 (body) and Report 293 (head) conversion factors |
| **CT organ dose** | Organ doses for head, chest, abdomen-pelvis and chest-abdomen-pelvis scans from Monte Carlo coefficients for ICRP-89 reference adult phantoms ([Lee et al., Med Phys 2011](https://pmc.ncbi.nlm.nih.gov/articles/PMC3055697/)), scaled per series by SSDE so patient size counts; ICRP 103 effective dose; stated uncertainty (±30 % adults, wider for children, approximate ranges or unknown size). Physicist patient-size correction (WED, effective diameter, lateral + AP, head size, weight, age) recalculates SSDE, organ and effective dose, keeps the automatic values and audits the change. Provider hook for NCICT once licensed |
| **CT image quality** | Global image noise for every CT exam, measured on a few sample slices per series pulled from PACS (soft-tissue noise map, after Christianson et al., AJR 2015; normalised to 3 mm; best series), shown next to dose. Noise reference level per standard protocol (typed in or set from the facility median) with a ±20 % band, so exams that are too noisy (dose too low) or too smooth (dose higher than needed) stand out; noise by protocol and scanner |
| **CMS1074 eCQM** | Internal estimate of the CMS "Excessive Radiation Dose or Inadequate Image Quality for Diagnostic CT in Adults" measure (CMS1074v3): CT category per exam from the standard protocol (physicist can override), size-adjusted DLP = DLP × exp(−(d − d<sub>k</sub>) β<sub>k</sub>), global noise, the 18 category thresholds from the specification, out-of-range rate by category and scanner, list of failing exams, CSV export. Editable β<sub>k</sub> / d<sub>k</sub> (see limitations below) |
| **Fleet harmonisation** | Every scanner side by side for each standard protocol: median CTDIvol, CTDIvol rescaled to a 30 cm (17 cm head) patient so patient mix doesn't masquerade as protocol difference, DLP, SSDE, noise and patient size, ratio to the fleet median and outlier flags |
| **Drift detection** | Weekly control charts (Shewhart individuals chart, limits from a baseline period, wider limits for low-volume weeks) per scanner × protocol for CTDIvol, size-normalised CTDIvol and noise; Western Electric rules (beyond 3σ, 2 of 3 beyond 2σ, 8-week shift); daily automatic check with e-mail / webhook notification; acknowledge / resolve; logged protocol changes drawn on the chart |
| **Protocol library** | Each scanner's protocols as actually run (from the dose reports): volume, last use, kVp, pitch, dose, noise; flags for unused (retire candidates), rarely used, duplicates on the same scanner (with their dose gap) and ungrouped names; active → review → retire → retired workflow; cross-scanner matrix; corrective-action / change log; CSV export |
| **Utilization** | Exams by hour × weekday heat map, exams per day, per-room volume, table time and utilization, staffing by shift (technologists seen, exams per technologist-shift) |
| **CT dose simulator** | What-if from an exam or typical values: kVp, mAs, tube current modulation strength, scan region and length, patient size, age and sex → CTDIvol, DLP, SSDE, organ doses, effective dose, predicted noise and CMS1074 result, side by side with the starting point |
| **Letters and reports** | Physicist dose report (with printed skin dose map, prior procedures, sign-off block), plain-language patient skin-dose notification letter, physician follow-up note. Editable sandboxed templates, draft → final → sent workflow, print / save as PDF, all audited |
| **Benchmarking** | Leapfrog Hospital Survey 8B pediatric CT (NQF #2820): DLP 25th/50th/75th percentile for routine head and abdomen/pelvis across five age strata, n<10 suppression, comparison with entered benchmarks, CSV export. ACR DIR-style de-identified series export with RadLex Playbook IDs. Facility and scanner comparison against reference levels |
| **Fluoro metrics** | Ka,r (reference point air kerma), KAP/DAP, fluoro/acquisition split, fluoro time, frames, per-event geometry (angles, kVp, mA, pulse rate) |
| **CT metrics** | CTDIvol and DLP per series, phantom (16/32 cm), SSDE (reported or calculated), summed CTDIvol, estimated effective dose (AAPM Report 96 k-factors, age-adjusted) |
| **Alerts** | Rule engine with **event**, **study** and **patient-cumulative (rolling window)** scopes; age / phantom / region / protocol-regex / device / patient-size filters; follow-up tracking; works when reports arrive out of order. Fewer false CT alerts: CTDIvol thresholds can scale with patient size (SSDE factors, on by default for the adult torso rule), and bolus-tracking / contrast-monitoring scans are recognised and left out of summed CTDIvol, peak SSDE, organ dose and per-series checks |
| **Workflow** | Acknowledge / resolve / reopen, timestamped notes, patient follow-up checkbox, e-mail and webhook (Teams/Slack) notifications (PHI optional) |
| **Analysis** | Dashboard, patient dose timeline with trailing 12-month totals, per-device/protocol median and 75th percentile (local DRL basis), CSV export |
| **Security / HIPAA** | Active Directory / LDAP sign-on with roles from AD groups (plus break-glass local admin), DICOM-TLS (incl. mutual TLS) for the receiver and PACS, account lockout, idle timeout, CSP and other security headers, CSRF protection, per-user API keys, audit log of sign-ins, views, exports and changes |

### Default alert rules

| Rule | Basis |
|---|---|
| Fluoro Ka,r ≥ 3 Gy (warning) | NCRP 168 first notification level |
| Fluoro Ka,r ≥ 5 Gy, KAP ≥ 500 Gy·cm² (critical, follow-up) | NCRP 168 Substantial Radiation Dose Level |
| Fluoro time ≥ 60 min | NCRP 168 |
| Patient cumulative Ka,r ≥ 5 Gy in 60 days (≥2 procedures) | NCRP 168 look-back |
| Patient cumulative Ka,r ≥ 15 Gy in 12 months | Joint Commission sentinel-event review (PSD > 15 Gy) |
| Estimated peak skin dose ≥ 3 Gy (follow-up); cumulative estimated PSD ≥ 15 Gy in 12 months (critical) | NCRP 168 / SIR skin follow-up; Joint Commission sentinel event |
| CT CTDIvol notification values: adult head 80 (applied from age 6), adult torso 50 (from age 10, size-adjusted), pediatric head 50 / 60, pediatric torso 10 (32 cm) / 25 (16 cm), brain perfusion 600, cardiac retrospective 150 / prospective 50 mGy | AAPM Dose Check notification values |
| CT summed CTDIvol ≥ 1000 mGy in one exam (critical) | FDA / AAPM alert value |
| CT cumulative estimated E ≥ 100 mSv in 12 months (notice) | Local policy example |

Every threshold is editable in the UI under **Alert rules**. You can add rules there too, and
"Re-run rules on all studies" applies changes to history.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

dosetrack init                                   # tables, default rules, standard protocols
dosetrack create-user admin --role admin         # prompts for a password (10+ chars)
dosetrack demo                                   # optional: ~140 synthetic reports with alert examples
dosetrack serve --with-scp                       # web on :8000, DICOM receiver on :11112
```

Open http://localhost:8000. To send a test object: `storescu -aec DOSETRACK localhost 11112 report.dcm` (dcmtk).

### Docker

```bash
cp .env.example .env    # set DOSETRACK_SECRET_KEY and the database password
docker compose up -d
docker compose exec app dosetrack create-user admin --role admin
```

This runs the app with PostgreSQL. Web is on port 8000, DICOM on port 11112.

## Connecting PACS

The recommended feed is PACS, not individual modalities. Create a PACS forwarding rule for SOP Class
`1.2.840.10008.5.1.4.1.1.88.67` (and `.88.76` for Enhanced RDSR) to AE `DOSETRACK`, port 2762 (TLS)
or 11112. Then set the `DOSETRACK_PACS_*` variables so DoseTrack reconciles hourly, and back-load history with
`dosetrack pacs-query --from 2026-01-01 --to 2026-01-31`. Step-by-step instructions are in
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) §6. Modalities can still send directly if needed.

## Configuration (environment variables)

| Variable | Default | |
|---|---|---|
| `DOSETRACK_DATABASE_URL` | `sqlite:///./data/dosetrack.db` | e.g. `postgresql+psycopg://user:pw@db/dosetrack` |
| `DOSETRACK_SECRET_KEY` | — | **Set this.** Signs session cookies |
| `DOSETRACK_BASE_URL` | `http://localhost:8000` | Used in notification links; `https://` enables secure cookies |
| `DOSETRACK_SCP_AE_TITLE` / `_PORT` / `_ALLOWED_AES` | `DOSETRACK` / `11112` / any | DICOM receiver |
| `DOSETRACK_SMTP_HOST` … `_NOTIFY_EMAILS` | off | E-mail alerts |
| `DOSETRACK_WEBHOOK_URL` | off | JSON `{"text": …}` POST for Teams/Slack-style webhooks |
| `DOSETRACK_NOTIFY_MIN_SEVERITY` | `warning` | `notice` / `warning` / `critical` |
| `DOSETRACK_NOTIFY_INCLUDE_PHI` | `false` | Leave off unless the channel is approved for PHI |
| `DOSETRACK_KEEP_RAW_OBJECTS` | `true` | Archive received DICOM under `data/rdsr/` |
| `DOSETRACK_SCP_TLS_*` | off | DICOM-TLS listener (port 2762), certificate, CA, mutual TLS |
| `DOSETRACK_PACS_*` | off | PACS AE/host/port, TLS, C-MOVE or C-GET, poll interval, look-back |
| `DOSETRACK_LDAP_*` | off | AD/LDAP URL, service account, user search, group-to-role mapping |
| `DOSETRACK_FACILITY_NAME`, `_FACILITY_DEPARTMENT`, `_PHYSICS_CONTACT`, `_SKIN_FOLLOWUP_CONTACT` | placeholders | Used in letters and reports |
| `DOSETRACK_ORGAN_DOSE_PROVIDER` | `icrp-ref` | `ncict` once a licensed NCICT is connected |
| `DOSETRACK_WED_FROM_IMAGES` | `false` | Receiver accepts CT images to measure patient size for SSDE (pixels not stored) |
| `DOSETRACK_PACS_FETCH_WED_IMAGES` | `false` | After each PACS poll, pull sample axial slices for CT studies without a size or image noise |
| `DOSETRACK_IQ_IMAGES_PER_SERIES`, `_IQ_MAX_SERIES` | 5 / 3 | Slices sampled per series and series per exam for global noise |
| `DOSETRACK_DRIFT_CHECK_HOURS` | 24 | How often the protocol-library refresh and drift check run in the background (0 = off; `dosetrack drift-check` runs it by hand) |
| `DOSETRACK_UTILIZATION_OPEN_HOURS` | 24 | Staffed hours per day per room, for the utilization % |
| `DOSETRACK_SESSION_IDLE_TIMEOUT_MIN`, `_LOGIN_MAX_FAILURES`, `_LOGIN_LOCKOUT_MIN` | 30 / 5 / 15 | Session and lockout policy |

The full list with hospital examples is in `deploy/dosetrack.env.example`.

## REST API

Interactive docs: `/api/docs`. Authenticate with your session or `Authorization: Bearer <key>`
(create a key on the Users page).

- `GET /api/v1/studies?modality=XA&date_from=2026-01-01&alerted=true`
- `GET /api/v1/studies/{id}`: study with all irradiation events
- `GET /api/v1/patients/{patient_id}/dose-history`: per-study doses and rolling totals
- `GET /api/v1/alerts?status=open&severity=critical`
- `POST /api/v1/alerts/{id}/acknowledge` with `{"notes": "...", "resolve": false, "followup_completed": true}`
- `POST /api/v1/rdsr`: multipart upload of DICOM files
- `GET /api/v1/stats/summary`, `GET /api/v1/rules`, `GET /api/v1/health`

## Architecture

```
modality / PACS ──C-STORE──▶ scp.py ─┐
web upload / API / CLI import ───────┼─▶ ingest.py ─▶ rdsr/parser.py (SR tree → ParsedReport, unit normalisation)
                                     │        │
                                     │        ├─▶ models.py (Patient, Device, Study, IrradiationEvent, …)
                                     │        ├─▶ alerts.py (rule engine: event / study / cumulative)
                                     │        └─▶ notify.py (SMTP, webhook)
web/app.py (Jinja UI) + web/api.py (REST) ◀── queries.py
```

Python 3.10+, FastAPI, SQLAlchemy 2, pydicom, pynetdicom, and Chart.js (vendored, so it works offline).
Use SQLite for a single box and PostgreSQL for production.

## Tests

```bash
pytest                                       # synthetic RDSRs: parser, units, alerts, merge, web, auth
DOSETRACK_SAMPLES=/path/to/rdsrs pytest      # plus your own vendor files
```

The parser has been checked against 20 real vendor RDSRs from the OpenREM test set (GE, Siemens,
Philips, Canon/Toshiba, Eurocolumbus, including biplane, mGy-unit and "continued" reports). Those
files aren't bundled here because of their licence.

## Upgrading from v0.2

v0.3 only adds tables and columns. On start-up DoseTrack adds missing columns to an existing database
automatically. Then run once:

```bash
dosetrack init        # adds the new alert rules, letter templates and Leapfrog exam groups
dosetrack recompute   # skin dose maps and SSDE for studies already stored, then re-checks alert rules
```

## One Physics look (v0.19)

The app uses the One Physics logo, its blue (#0085C5) on white, and rounded lettering close to the logo's (Sora, SIL Open
Font License, bundled in `dosetrack/web/static/brand/`, so nothing is fetched from the internet). Buttons and links use a
slightly darker step (#0074AC) so their text meets WCAG AA contrast. Red, orange and amber are kept for alerts. The skin
dose map, printed letters and the utilization heat map use the same blue, light to dark. Dark mode follows the computer's
setting. If `DOSETRACK_BRAND_NAME` is set, that name is shown as text instead of the logo.

## Scan range on the patient's topogram (v0.18)

* **Topogram:** when CT images are pulled (`DOSETRACK_PACS_FETCH_WED_IMAGES=true`), a reduced picture of the
  localizer is kept for `DOSETRACK_LOCALIZER_KEEP_DAYS` (90) and the scan range on the study page is drawn on it,
  front or side view, placed by the image's own z positions. `DOSETRACK_KEEP_LOCALIZERS=false` turns it off.
* **Phantom:** without a topogram the range is drawn on a simulated topogram of a man or a woman instead of an
  outline, with organ shapes on request. It is made from the Visible Human Project CTs (U.S. National Library of
  Medicine, via NCI Imaging Data Commons, doi:10.5281/zenodo.24544425, CC BY 4.0, modified; organs outlined with
  TotalSegmentator) and stretched along the body so organs sit where the organ dose model has them. It is scaled to
  the patient's height. Dose results do not depend on the picture.
* **Editor:** the body is drawn to scale, bands have grips, thin bands are easier to grab, start and end are shown
  in cm while dragging.
* Exams already in the database show the phantom until their localizer is pulled again.

## Remote consulting without opening the network (v0.17, One Physics edition)

A consulting physicist can watch several hospitals' doses and trends while each server stays inside its hospital.
Nothing new faces the internet, and the server still makes no outbound internet connection.

**1. Consultant role over the hospital's own remote access.** The hospital gives the consultant a VPN or virtual
desktop login, plus a DoseTrack account in the `consultant` role. That is a local account, or membership of the AD
group set in `DOSETRACK_LDAP_GROUP_CONSULTANT`. A consultant can do everything a physicist does (review, acknowledge,
skin follow-ups, reports) but cannot manage users or system settings. Extra safeguards:
- `DOSETRACK_CONSULTANT_NETWORKS`: CIDRs (the VPN address pool) the consultant may sign in from. Any other address
  is refused, and a live session from elsewhere is dropped. Behind a reverse proxy that is not on 127.0.0.1, list it
  in `DOSETRACK_TRUSTED_PROXIES` so the real address is used.
- An access end date for any account (Users page). It is meant for consultants, who are flagged if they have none.
- Sign-out after `DOSETRACK_CONSULTANT_IDLE_TIMEOUT_MIN` (default 15) idle minutes.
- Every page a consultant opens is written to the audit log and listed under **account menu → Consultant access**.

The consultant lands on **Sites overview** (`/consult`). It shows every hospital on this server, from each scanner's
Institution Name. For each one you get exams, new alerts per 100 exams against the period before, open critical and
warning alerts, the oldest open alert, Ka,r ≥ 5 Gy, late or due skin follow-ups, drift signals and overdue surveys.
The hospital needing the most attention is listed first. Clicking a number opens the data behind it for that hospital.
A weekly chart shows alerts per 100 exams by site.

**2. Opt-in de-identified digest.** It is off until a hospital administrator turns it on under
**Consultant access**. It goes daily or weekly at a set hour, by e-mail through the hospital's own relay
(`DOSETRACK_SMTP_*`). It holds counts, trends, rule names, dose values, site and scanner names (scanner names can be
replaced by "CT A") and alert reference numbers with links that only work over the VPN. It never holds patient
names, IDs, accession numbers, ages or dates finer than the period. A preview shows the next digest exactly. Every
digest built is stored word for word with its SHA-256 and listed on the same page. IT can forbid the digest whatever
the app says with `DOSETRACK_CONSULT_DIGEST_ALLOWED=false`.

A central multi-site portal (sites pushing data to a One Physics server) is deliberately not built. It would need a
new outbound connection, a BAA and a longer security review.

## Upgrading from v0.16

Start-up adds the `users.access_expires` column and the `consult_digests` table. Nothing changes until you create a
consultant account or switch the digest on.

## Units that send no dose report (v0.16)

Some scanners send no RDSR. DoseTrack now gets their dose two other ways, used only when no dose report exists for
the exam and replaced automatically when one arrives later.

**CT image headers.** Most CT scanners write CTDIvol into every image header (0018,9345) with kV, mA, pitch,
collimation and the slice position. When the hourly PACS query finds a CT exam with no dose report (after
`DOSETRACK_FALLBACK_WAIT_HOURS`, default 2), DoseTrack pulls the first and last image of each axial series, reads
the headers (pixels are never stored) and builds the exam's dose record:

* reconstructions of the same acquisition (soft tissue and lung kernels, thin and thick) are counted once: same
  CTDIvol (±1 %) and kV, and the same acquisition time (±10 s), or overlapping range within 2 minutes;
* localizers, MPR/MIP/3D and screen saves are skipped;
* DLP ≈ CTDIvol × (reconstructed range + one slice). Overranging is not visible in images, so helical DLP is
  usually a few to ~15 % low. Exams are marked "from images" everywhere.

Images pushed to the receiver work too (finished 5 minutes after the last image).

**Dose screens with physicist templates (OCR).** Units that send only a picture of the dose summary:

1. The first screen of a new layout (manufacturer, model, software version, image size) waits under
   *QA & reports › Dose screens* and on *Scanner data*.
2. A physicist opens it, picks a value from the list first (Total DLP, CTDIvol and DLP columns, Air Kerma, DAP,
   fluoro time…) and the unit shown, then drags a box around it (v0.16.1), presses *Test read* to see what the OCR reads, and saves. That is the template.
3. Every later screen of that layout is read by **Tesseract on the DoseTrack server** (no network). Each value
   must read cleanly (confidence ≥ 60), be plausible, and CT rows must add up to the total. Anything else sends
   the screen to review (also how a software update that moves values is caught: a new software version means a
   new layout).
4. Values are stored as **unconfirmed** (badge on studies and alerts; alert rules still run). A physicist checks
   them against the picture and confirms; the picture is then deleted. Unconfirmed pictures are deleted after
   `DOSETRACK_SCREEN_KEEP_DAYS` (30) days; values stay.

**Fluoroscopy / IR screens (v0.16.2).** Boxes can also hold biplane totals (Plane A and Plane B DAP and Air Kerma:
totals are summed, the peak plane Ka,r is kept for the alert rules) and a run table: plane (A/B), RAO/LAO and
CRA/CAU angles (text like "RAO 15" or signed numbers; LAO and CRA positive as in DICOM), Air Kerma and DAP per run.
With a run table DoseTrack builds an approximate skin dose map from the angles: air kerma per run as shown, or the
(plane) total shared out by each run's DAP, or equally when no per-run dose is shown. Field size, distances and table
position use the map's standard values, and the map says so.

Install the OCR engine once: `apt install tesseract-ocr` (or set `DOSETRACK_TESSERACT_CMD`). The health page shows
"Dose screens (OCR)" when it is missing or screens are waiting.

Settings: `DOSETRACK_IMAGE_DOSE_FALLBACK` (true), `DOSETRACK_DOSE_SCREENS` (true), `DOSETRACK_FALLBACK_WAIT_HOURS`
(2), `DOSETRACK_TESSERACT_CMD` (tesseract), `DOSETRACK_SCREEN_KEEP_DAYS` (30), `DOSETRACK_FALLBACK_SWEEP_MINUTES` (5).
With C-MOVE, the receiver now also accepts CT image and Secondary Capture storage when these are on.

## Upgrading from v0.15

Start-up adds the new columns (`studies.dose_source`, `dose_confirmed_by`, `dose_confirmed_at`) and tables
(`image_series_dose`, `screen_templates`, `dose_screens`). Install `tesseract-ocr` if any unit sends dose screens.
Existing studies are unchanged (dose source = dose report).

## New scanners without software updates (v0.15)

A scanner whose dose report looks different needs no code change in most cases. The parser finds values by their
standard DICOM codes, wherever the vendor nests them, and v0.15 makes sure nothing a scanner sends is lost or
silently wrong:

- **Everything is kept.** Each report's whole content tree is stored (`report_trees`), and every value the parser
  does not read into a named column is kept with the exam (`studies.extras`, `irradiation_events.extras`), vendor
  codes and short private header values included. Physicists see the tree on a study (*Report contents*), and all
  of these items appear in custom charts under **Other report items**.
- **Scanner data check** (*QA & reports › Scanner data*): for each unit, which expected values arrive (CTDIvol, DLP,
  phantom, KAP, Ka,r, fluoroscopy time, angles, ...), what each is needed for, which other items it sends, and a
  **new** badge for units whose first exam is under 30 days old. A health check warns when a unit sends no value for
  something DoseTrack needs.
- **Plausibility checks.** Unknown units and impossible values (for example a total KAP 10 000× too large, a
  negative kVp, DLP far from CTDIvol × scan length) are flagged on the study, the scanner page and the health check,
  with the likely unit slip named. Values are never changed or dropped, and alert rules still check them.
- **Code aliases** (*Scanner data › Other report items and code aliases*): map a vendor item to the standard field
  it stands for (for example `99VEND:CTDIV` → CTDIvol). New reports use it at once. Every alias is audited.
- **Re-read saved reports** (button on the Scanner data pages, or `dosetrack reparse [--device ID] [--since
  YYYY-MM-DD] [--no-retry]`): applies the current software and aliases to past exams. Values are filled in or
  corrected, never blanked; physicist edits are kept; reports that failed before are tried again; dose estimates
  and alert rules are recomputed for exams that changed. Needs `DOSETRACK_KEEP_RAW_OBJECTS=true` (the default).

Checked against 26 public vendor test reports (OpenREM test files: GE, Siemens, Philips, Canon/Toshiba, Carestream,
Spectrum Dynamics, Eurocolumbus): all CT reports give CTDIvol and DLP for every scan series, all fluoroscopy reports
give KAP and Ka,r. This found and fixed two issues: mammography reports were read as radiography (now ignored, as
intended), and average tube current is now used when a fluoroscopy unit sends no tube current.

Not covered: a scanner that sends no dose report at all (only a dose screen image).

## Upgrading from v0.14

Additive: new columns and tables are created at start-up. Run `dosetrack reparse` once to store the report
contents and extra items for exams received before v0.15 (it also re-checks units and plausibility).

## Time savers for physicists and technologists (v0.14)

**Technologists**
- **One-tap alert reasons** (My scanners, alert page): each reason is a button. The likely reasons for the exam are highlighted first (large patient from size or weight, possible repeat from the series, extended range, complex case for fluoroscopy, and the reasons you chose before for the same rule). Keys `j`/`k` choose the alert and `1`–`9` pick the reason. "Other" needs a short note. One tap covers the whole problem: related alerts on the exam get the same reason. New reason: *Requested by the operating or ordering physician*.
- **My week** (`/scorecard`): CT centring within 2 cm, protocol adherence, at or below reference level, possible repeats, alert reasons within 24 h and fluoroscopy time against the department, with an 8-week trend, "what went well" and one thing to try. It's for coaching: there is no ranking or combined score, and only the technologist and physicists see a card. Technologists are matched to the Operator name in the dose reports. If the spelling differs, they pick the names they appear under (stored in `operator_names`).

**Physicists**
- **Review queue** (`/review`): one inbox ranked P1–P3. It holds alerts for physicists (one per problem, with the technologist's reason), skin follow-ups due, drift signals, protocol changes to approve, reports to sign, overdue or out-of-tolerance surveys and unmapped protocol names. Keys: `j`/`k`, `Enter`, `a` appropriate, `x` action, `f` false alarm, `s` skin follow-up, `?` help.
- **Skin follow-up template** (`/followups`): pre-filled from the exam (peak skin dose, Ka,r, KAP, skin area, dose band). It has a dated plan that grows with dose (tell the patient and physician; phone check at 2–4 weeks; more checks from 5 and 10 Gy; risk management and dose reconstruction above 15 Gy). You can log contacts and a finding. Completing it marks the alert's follow-up done.
- **Monthly and annual reports** (`/reports`): drafted automatically (`DOSETRACK_REPORT_DAY`, default day 2 of the month; the annual report on 15 January). They cover exam volume, significant events (Ka,r ≥ 5 Gy, peak skin dose ≥ 3 Gy, possible sentinel events above 15 Gy, CT critical alerts) with follow-up status, alert outcomes, reference levels, drift and protocol changes, physics surveys, the CMS1074 estimate and a documentation checklist for The Joint Commission and ACR. The reference wording is editable, because standard numbers change between editions. Reports contain no patient names or IDs. Signing needs your typed name and freezes the HTML with its SHA-256. The annual report adds ICRP 135 local DRLs (75th percentile of scanner medians, with two or more scanners), which you can apply one by one. With one scanner the median is shown as a typical value for comparison only.
- **Protocol change workflow** (`/protocol-changes`):
  1. Propose the change. The baseline is the medians of the last 90 days on that scanner and exam.
  2. The CT simulator predicts CTDIvol, DLP, SSDE, effective dose and noise.
  3. Another physicist approves it, or you approve it yourself, which is recorded as a self-approval. You can also record the radiologist's name.
  4. Mark the change live. It goes into the change log, which shows as a marker on the trend charts.
  5. DoseTrack compares the exams before and after automatically: medians, % change against the prediction, and a Mann-Whitney U test. Size-normalised CTDIvol is included. The proposal is verified once the after-window ends with enough exams.
- **Physics surveys** (`/surveys`): enter displayed vs measured Ka,r and KAP (fluoroscopy) or CTDIvol (CT). DoseTrack shows the correction factors and flags:
  - out of tolerance: Ka,r and KAP ±35 % (IEC 60601-2-43), CTDIvol ±20 % (ACR CT QC manual)
  - drift: more than 10 % since the last survey
  - overdue: no survey in over 12 months

  All of these limits are editable. A fluoroscopy survey can be applied as the unit's skin-dose correction factors.
- **Sites**: the header menu narrows the review queue, alerts, studies, surveys and reports to one hospital on this server (from each scanner's Institution Name). For other DoseTrack servers you consult for, import each site's de-identified monthly summary on `/sites`. The checksum is verified, and files with patient-level fields are refused. The page compares the sites month by month: alerts per 100 exams, CT 75th percentile against reference, Ka,r ≥ 5 Gy, CMS1074 and drift. Servers are never connected to each other.

Every new chart has labelled x and y axes with units. Clicking a data point opens the data behind it (an exam, a week, a survey or a month).

### Cleaner top bar (v0.14.1)

The physicist bar had 16 tabs and wrapped onto two rows. Pages are now grouped into menus: Dashboard, Review, Alerts, Exams, Analytics, Protocols and QA & reports. A blue underline marks the current page, and the menu name shows which page you are on (for example "Protocols · Protocol changes"). System, the organ dose method and Sign out are in the account menu on the right. Technologists keep their short flat bar. Menus open on click or Enter, close with Escape, and arrow keys move inside them. On a phone the bar scrolls sideways.

## Upgrading from v0.13

The new tables (`physics_reports`, `skin_followups`, `protocol_proposals`, `physics_surveys`, `site_summaries`) and `users.operator_names` are added at start-up. The first monthly and annual drafts appear on the next report day; you can also build one on the Reports page. Monthly summaries now include `exams_total` and `alerts_total`, so the roll-up can show alerts per 100 exams even when per-rule counts are suppressed. Set `DOSETRACK_REPORT_DAY=-1` to turn off automatic drafts.

## Alert hygiene: avoiding alert fatigue (v0.13)

An alert that nobody reads is worse than none. v0.13 keeps alerts few, relevant and actionable:

1. **One alert per problem.** Alerts on the same patient and modality within 24 hours are grouped under the most severe one (shown as "+N related"). Closing the group leader closes the milder alerts in its group; a more severe alert is never closed with a milder one, it becomes the new leader. Cumulative rules fire once per patient, window and threshold.
2. **Delivery tiers.** Critical alerts are sent immediately (e-mail / webhook), warnings go in one daily digest (`DOSETRACK_DIGEST_HOUR`, default 7; no patient details), notices stay in the app. Each rule can override its tier. Repeats inside an already-notified group do not page again unless they are critical.
3. **Expected-high protocols.** Tick *Expected-high exam* on a standard protocol (perfusion, cardiac CTA, TIPS, CTO PCI…). Generic technique rules (CTDIvol, SSDE, DLP, KAP, fluoro time, effective dose) then compare against *factor × that protocol's reference level* (default 2×, never stricter than the generic limit). Skin dose, Ka,r, summed CTDIvol and cumulative limits are never relaxed.
4. **Learning from outcomes.** Closing an alert asks for an outcome: *appropriate, no action needed*, *action taken*, or *false alarm*. Bulk-acknowledged explained alerts are recorded as appropriate. When a rule has ≥ 20 closed alerts and ≥ 90% needed no action, *Alerts → Alert load* suggests a higher threshold that would have avoided most of them while keeping every alert that led to action (never for critical rules).
5. **Alert load dashboard** (`/alerts/fatigue`): interrupting alerts per 100 exams by week against a target (`DOSETRACK_ALERT_TARGET_PER_100`, default 1.0), and per rule, scanner and role: counts, outcomes, share needing no action, median time to acknowledge, open backlog. A dashboard tile *Interrupting alerts per 100 exams* is available too.
6. **Routing.** Each alert is for the roles that can act on it: technique alerts for technologists and physicists, skin dose, follow-up and cumulative alerts for physicists. Rules can override. Technologists' alert list shows their alerts by default. Per-role e-mail lists: `DOSETRACK_NOTIFY_EMAILS_PHYSICIST`, `DOSETRACK_NOTIFY_EMAILS_TECHNOLOGIST`.
7. **Snooze with a reason.** Snooze one alert (and its group), or a rule everywhere, on one scanner or for one protocol, for 1 day to 3 months, with a required reason. Rule snoozes still record and count alerts but don't deliver them, end on their own, and never apply to critical alerts. Active snoozes are listed on the Alert load page.

## Upgrading from v0.12

New columns and the `alert_snoozes` table are added at start-up. Existing alerts get a route and delivery tier from their rule and are not re-sent in the first digest; grouping applies to new alerts. `DOSETRACK_NOTIFY_MIN_SEVERITY` now only affects alerts created before v0.13; set tiers per rule instead.

## Build-your-own charts and click-through (v0.12)

**Custom chart widget.** Customize → Add widget → *Build your own* → *Custom chart*. Choose:

- **One row per** study (exam totals) or per irradiation event (each CT series or fluoro run).
- **Chart type:** line over time, bars by category, histogram, scatter, box plot (5th/25th/50th/75th/95th), table, or a single number.
- **x / y / statistic / split:** any of 94 fields read from the RDSR and DICOM header: study totals (CTDIvol, DLP, SSDE, effective dose by both methods, KAP, Ka,r, fluoro time, frames, peak skin dose, CMS1074 size-adjusted DLP), patient size (age, sex, weight, height, BMI, effective diameter, WED), centring, global noise, 16 organ doses, and per-event technique (kV, mA, exposure time, pitch, collimation, scan length, C-arm angles, SID, SOD, table height, field size, pulse rate, phantom, acquisition type, ...). Categories include scanner, manufacturer, model, standard protocol, series protocol, operator, performing and referring physician, hour, weekday and shift, age and size bands.
- **Filters:** modality, protocol, period, sex, age range, scanners, and up to five extra conditions on any field (for example `kV ≥ 120` or `Operator contains "smith"`).
- An optional **reference line** (DRL, target, action level).

Ten starter ideas are included (kV per scanner, CTDIvol vs size, pitch by series protocol, fluoro time by physician, Ka,r vs C-arm angle, monthly 75th percentile KAP per room, off-centre distance by technologist, noise vs SSDE, paediatric CTDIvol by age band, ...). The preview updates live. Axis titles and units come from the field definitions, so every custom chart has labelled x and y axes. Custom widgets export and import with the dashboard JSON.

**Hover.** Every chart shows the hovered point's value with its unit, and n where it is a statistic.

**Click-through.** Clicking a point, bar, histogram bin or box opens *Studies behind this point*: the same rows, buckets and groups the chart used, so the count matches what was hovered (newest 1,000 listed). Dashboard scatter dots open the study. Other pages: analytics bars → studies for that protocol; utilization days → that day's exams; fleet SPC weeks → that scanner/protocol week; patient history bars → the study; study event chart → the event row. Each click-through is written to the audit log.

## Upgrading from v0.11

No configuration changes. Start-up adds nothing to the schema (custom widgets are stored in the existing dashboard JSON).

## Customisable dashboards (v0.11)

Every user (physicist, technologist, viewer, admin) builds their own dashboards:

- **Tabs.** Several dashboards per user, e.g. "CT", "Cath lab", "My shift". Add one with **+ New dashboard**, starting
  from a preset (CT physicist, IR / fluoroscopy physicist, lead physicist, technologist, blank), from your role's
  default, or from a colleague's shared dashboard.
- **Customize.** Add widgets from a searchable library, drag them (or use the arrows), set each to ¼, ½, ¾ or full
  width, and open **Settings** to choose its metric, modality, scanners, standard protocol, period and title.
- **18 widget types:** number tiles (counts, medians, 75th percentiles, % above DRL, PSD ≥ 3 Gy, Ka,r ≥ 5 Gy, open
  drift signals, CMS1074 failing %, CT off-centre %, alerts waiting for a reason, ...), weekly trend with 25th–75th
  band and DRL line (one line or one per scanner), studies per week, distribution with median/75th/DRL markers,
  dose vs patient size scatter, protocol medians vs DRL, alerts, recent studies, highest-dose cases, skin
  follow-ups due, fleet outliers, drift signals, CMS1074 estimate, exams on my scanners, alerts waiting for a tech
  reason, system health, notes and quick links.
- **Filters cascade.** Each dashboard has its own scanners and default period; widget settings left on "dashboard"
  follow them, and the **Period** menu changes the period for one look without saving.
- **Sharing.** "Share with colleagues" lets others view and copy a dashboard (never edit it).
- **Role defaults.** A physicist or admin can make a dashboard the starting dashboard for new users of a role
  (More → Set role default). Users can return to it with **Reset to role default**.
- **Export / import.** Export a dashboard as a small JSON file and import it at another DoseTrack site (useful for a
  consulting physicist). Scanner and protocol choices that do not exist at the new site are dropped; nothing else
  is in the file (no patient data).

Technologists now land on their dashboard (default "My shift": exams on my scanners, alerts waiting for a reason,
centring, prior dose check link); **My scanners** is still in the menu.

## v0.11.1: labelled axes

Every graph now has an x and a y axis, each titled with its quantity and unit (dashboards, analytics, patient history,
study event charts, fleet drift, utilization, the skin dose map and the scan-range drawing). A test fails if a new
chart is added without both axis titles.

## Upgrading from v0.10

Install the new version and restart; the `dashboards` table is created at start-up. Each user's first visit
creates their dashboard from their role default (or the built-in preset). Nothing else changes.

## Upgrading from v0.9

v0.10 (selectable organ dose methods) adds a table and a column, created at start-up. Then run once:

```bash
dosetrack recompute   # calculates all three organ dose methods for stored CT studies
```

What changed:
* **Three CT organ dose methods**, all calculated for every CT study and compared side by side on the study page:
  * **ICRP reference phantoms (Lee et al. 2011)**, the existing default: every exam with a head, chest or
    abdomen-pelvis range, every ICRP 103 organ, uses the patient's scan range from the localizer.
  * **Turner et al. 2011** (Med Phys 38:820, Table 2): size-corrected coefficients from patient perimeter for the
    7 organs fully inside an abdominal scan (liver, stomach, adrenals, kidneys, pancreas, spleen, gall bladder).
    Other organs are taken from the ICRP method and marked.
  * **Duke XCAT** (Samei group): adults from Sahbaee et al. 2014 (Med Phys 41:072104, Tables II and III: chest,
    liver, liver-to-kidney, abdomen organ fits; effective dose for 10 body protocols), children from Tian et al.
    2014 (Radiology 270:535, Tables 4 and 5: chest, abdomen-pelvis).
* **Settings → CT organ dose method** (System page): a physicist picks the default used for headline organ
  doses, effective dose, letters and exports, and can recalculate stored studies. A physicist can override the
  method for one study. When the chosen method doesn't cover a study, the ICRP method is used and the page says why.
* **Uncertainty per organ**: published fit residual, coefficient rounding and 20 % for tube current modulation
  (all three methods use fixed tube current coefficients), per AAPM Report 246 (2019).
* **Not available, by design:** Duke adult abdomen-pelvis, chest-abdomen-pelvis and pelvis organ fits are only in
  the paper's supplementary material, which is not openly available, so they are not approximated (Duke effective
  dose for those exams is still shown, from Table III). NCICT and VirtualDose need licences.
* **Fix:** exams named "cardiac" were classified as head (the head pattern matched "iac" inside "cardiac"), which
  used the head k-factor for effective dose. They are now chest. Run `dosetrack recompute`.

## Upgrading from v0.8

v0.9 (keep it internal) adds two tables, created at start-up, and the `cryptography` package. Nothing to
recompute. The self-test runs by itself the first time v0.9 starts.

What changed:
* **Air-gapped mode** (`DOSETRACK_AIRGAP=true`, default): the program refuses any outbound connection that is not
  to a loopback, private or link-local address, before a packet leaves the server, and lists blocked attempts on
  **System → Health**. DoseTrack already made no internet calls and serves every asset itself; the guard makes
  that enforced rather than promised. Extra internal hosts: `DOSETRACK_EGRESS_ALLOW`.
* **Health checks** every 15 min (database, disk, receiver, parse failures, quiet scanners, PACS, backups,
  certificates, air gap, self-test, mail relay, LDAP, jobs). A check that gets worse e-mails the internal relay
  (no PHI) and shows a banner to physicists. `dosetrack health` for the hospital's own monitoring.
* **Self-test:** synthetic CT and fluoroscopy reports through parsing, dose, alerts, de-identification, templates
  and the air-gap guard, in a throw-away database. Runs for each new version, after updates, and on demand.
* **De-identified diagnostic bundle** (System → Health, `dosetrack diag-bundle`): logs and diagnostics with
  identifiers replaced by keyed tokens, dates shifted, secrets removed, optional PS3.15 de-identified dose
  reports, and a manifest with SHA-256 for review. Only the site can resolve tokens (`dosetrack diag-lookup`).
* **Signed offline updates** (`dosetrack update keygen | build | verify | install`): Ed25519 signature checked
  against keys the site installed, every file hashed, database backed up, `pip --no-index` from the package only,
  then `init` and the self-test.
* **Backups:** `dosetrack backup` (SQLite online copy, keeps 14).
* **Monthly summary** (System → Health, `dosetrack summary-export`): aggregate numbers only, small cells suppressed.

## Upgrading from v0.7

v0.8 (localizer, scan range, height and centering) adds columns only, created at start-up. Then run once:

```bash
dosetrack recompute   # maps each CT series onto the phantom and recomputes organ dose and alerts
```

Studies get the full scan-range treatment once their localizer and first/last axial slices are pulled
(forward rule, or the hourly reconciliation for CT studies from the last 7 days). Only derived numbers are stored
(outline widths every 1 cm, vertex, shoulder, z positions, centering offsets). Since v0.18 a reduced picture of the
localizer is also kept for 90 days (see v0.18).

What changed:
* **Localizer:** the CT scout (frontal and/or lateral) is pulled from PACS. DoseTrack finds the body outline,
  the top of the head (only when there is air beyond it) and the shoulders, and places each series on the
  phantom from the RDSR Top/Bottom Z Location of Scanning Length (113897/113898, else the reconstructed volume).
* **Scan range editor (physicists):** on the study page each series is a band on the localizer outline next to
  the organs. Drag or type the start/end, give a reason and recalculate. The automatic range is kept, every
  change is logged with E before and after, and *Restore automatic* puts it back.
* **Organ dose from the scan range:** organ doses come from the fraction of each organ inside the scanned
  range (ICRP 89 organ extents fitted to Lee et al. 2011 reference ranges, with a 4 cm scatter tail).
  Reproduces Lee's head/chest/abdomen-pelvis values within 10 % (median 3.8 %). Medium/low placement
  confidence adds 10 / 15 percentage points of uncertainty. Studies without a localizer keep the v0.7 method.
* **Height:** DICOM PatientSize or a physicist entry scales organ positions along the body
  (height ÷ 176 cm male, 163 cm female, ICRP 89).
* **Miscentering:** vertical and lateral offset from isocentre are measured on the axial slices (attenuation-
  weighted centroid, table height from the image position). Peripheral organs (breast, thyroid, skin, eye lens,
  gonads) are scaled 1.00 / 1.15 / 1.45 at 0 / 3 / 6 cm (Li 2007 AJR 188:547; Toth 2007 Med Phys 34:3093;
  Habibzadeh 2012). SSDE is **not** corrected: size comes from axial images, and the tube-current-modulation
  effect of a mis-centred localizer is already in CTDIvol (Kaasalainen 2014; Terashima 2019; Kuriyama 2020).
* **Technologist feedback:** exams 2 cm or more off isocentre get an off-centre badge on *My scanners*
  (warning at 4 cm), with each unit's share of off-centre exams.

Limits: the organ model is a reference-phantom estimate (about ±20–30 % for an individual patient, more for
organs at the range edge). The miscentering factor applies to peripheral organs only and is held at the 6 cm value beyond 6 cm.

## Upgrading from v0.6

v0.7 (physics audit) adds columns only, created at start-up. Then run once:

```bash
dosetrack init        # adds the prospective cardiac rule; moves the adult head / torso rules to age 6 / 10
dosetrack recompute   # re-classifies wide-beam volume scans, recomputes E, skin dose maps and alerts
```

What changed:
* **Effective dose (DLP × k):** body DLP reported in the 16 cm phantom (common for children) is converted to the
  32 cm phantom before the AAPM Report 96 k-factor is applied (factor 0.5). Before, those E values were about
  2× too high.
* **Head and neck exams:** combined head-and-neck scans (e.g. CTA head and neck) use the AAPM Report 96
  "head & neck" k-factor (adult 0.0031) instead of the head-only value (0.0021), which understated E by about 30 %.
* **Bolus tracking:** a stationary acquisition with a beam of 80 mm or more (Canon ONE, GE Revolution volume
  head and cardiac scans) is a diagnostic scan, not bolus tracking, so it counts in CTDIvol alerts again.
* **Image sampling:** series named "low dose" or "screening" are no longer skipped for noise and patient size.
* **AAPM notification values:** children 6–17 (head) and 10–17 (torso) had no rule; new prospective cardiac
  50 mGy rule (sequenced or volume acquisitions).
* **Fluoroscopy calibration:** enter each unit's Ka,r and KAP correction factor (measured ÷ displayed, from the
  annual physics test) on the Devices page; skin dose maps use them. Alerts still use displayed values.
* **Technologist role:** `DOSETRACK_LDAP_GROUP_TECHNOLOGIST`. Technologists land on *My scanners*: recent exams
  on their units, alerts waiting for their reason, a prior-dose check before a fluoroscopy case and the protocol
  reference. Physicists see the reason on every alert and can acknowledge routine-explained warnings in one step.

## Upgrading from v0.5

v0.6 adds three tables, created at start-up. Then run once `dosetrack drift-check` to build the protocol
library and the first drift check (it then runs daily by itself).

## Upgrading from v0.4

v0.5 adds columns and one table, which are created at start-up. Then run once:

```bash
dosetrack init        # CMS1074 category parameters, suggested categories for the standard protocols,
                      # size adjustment on the default adult torso CTDIvol rule
dosetrack recompute   # flags bolus-tracking series, recalculates summed CTDIvol, SSDE, organ dose and CMS1074
dosetrack wed-fetch --days 90   # measure image noise on recent CT exams (needs PACS query/retrieve)
```

## CMS1074: what is and isn't official

* Thresholds, categories, the size-adjustment formula and the β<sub>k</sub> coefficients are from the CMS1074v3
  specification and the AAPM 2024/2025 meeting handouts that reproduce it. The expected diameters d<sub>k</sub>
  are not readable in any public source we found: DoseTrack ships 28.1 cm (the CMS median effective diameter
  quoted at AAPM 2025) for trunk categories and placeholders for head, neck and extremity. Replace them on
  **CT quality → CMS1074 settings** when you have the official values.
* For submission CMS requires the category, global noise and size-adjusted dose to come from the measure's
  translation software (Alara Imaging), with the category assigned from ICD-10 and CPT codes and the result
  sent through the EHR. DoseTrack's numbers are an independent estimate for finding and fixing out-of-range
  protocols before you report. They can differ from the official software.

## Roadmap (towards Radimetrics/Imalogix parity)

Done in v0.2: PACS query/retrieve, protocol mapping, AD sign-on, DICOM-TLS.
Done in v0.3: skin dose maps, SSDE / water-equivalent diameter, letters and reports, Leapfrog / DIR / facility benchmarking.
Done in v0.4: CT organ dose (ICRP reference phantoms), physicist size corrections.
Done in v0.5: CT global noise and noise reference levels, CMS1074 eCQM estimate, size-adjusted CTDIvol alerts, bolus-tracking exclusion.
Done in v0.6: fleet comparison, drift detection with control charts, protocol library and change log, utilization and staffing, CT dose simulator.

1. **NCICT organ dose** (NCI licence needed) through the `OrganDoseProvider` hook in `dosetrack/organdose.py`; ICRP Publication TG113 reference CT coefficients once ICRP publishes the final data.
2. **Patient-specific skin dose** using table/pad attenuation measured per room and vendor table-position conventions confirmed on site.
3. **Legacy CT dose screens**: OCR of the secondary-capture dose page from scanners without RDSR.
4. **Database migrations** (Alembic) for schema changes beyond added columns.
5. **Dose in the radiology report** (PowerScribe / RIS outbound), technologist analytics, HL7/FHIR, SAML/OIDC.
6. **Vendor protocol exports**: read scanner protocol-tree exports (where the vendor allows) so the library also shows protocols that are stored but never run; RIS timestamps for exact table time.
