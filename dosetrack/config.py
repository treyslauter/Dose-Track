"""Application settings, read from environment variables (prefix DOSETRACK_) or a .env file."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DOSETRACK_", env_file=".env", extra="ignore")

    # Product name shown in the header, page titles, sign-in page and reports
    brand_name: str = ""  # empty = built-in name of this edition

    # Storage
    database_url: str = "sqlite:///./data/dosetrack.db"
    data_dir: Path = Path("./data")
    keep_raw_objects: bool = True  # archive every received RDSR on disk

    # Web
    secret_key: str = "change-me-in-production"
    base_url: str = "http://localhost:8000"
    session_max_age_s: int = 8 * 3600

    # DICOM receiver (C-STORE SCP)
    scp_ae_title: str = "DOSETRACK"
    scp_port: int = 11112
    scp_bind: str = "0.0.0.0"
    # Comma-separated list of calling AE titles allowed to send; empty = accept all
    scp_allowed_aes: str = ""

    # DICOM TLS (receiver). Standard DICOM-TLS port is 2762.
    scp_tls_enabled: bool = False
    scp_tls_port: int = 2762
    scp_tls_cert: str = ""  # PEM server certificate (chain)
    scp_tls_key: str = ""  # PEM private key
    scp_tls_ca: str = ""  # PEM CA bundle used to verify client certificates (mutual TLS) and PACS
    scp_tls_require_client_cert: bool = False
    scp_plain_enabled: bool = True  # keep the unencrypted listener (set false for TLS-only)

    # PACS query/retrieve (pull RDSRs from PACS to catch anything the forward rule missed)
    pacs_enabled: bool = False
    pacs_ae_title: str = ""
    pacs_host: str = ""
    pacs_port: int = 104
    pacs_tls: bool = False  # connect to PACS with TLS (uses scp_tls_cert/key/ca)
    pacs_retrieve: str = "move"  # move (PACS sends to our receiver) | get (pull on the same association)
    pacs_modalities: str = "CT,XA,RF"  # studies to search; the RDSR itself is found in their SR series
    pacs_poll_minutes: int = 60  # 0 disables the scheduled poll
    pacs_lookback_hours: int = 48
    pacs_timeout_s: int = 60

    # Hospital directory sign-on (LDAP / Active Directory)
    ldap_enabled: bool = False
    ldap_url: str = ""  # ldaps://dc1.hospital.local:636  (or ldap://...:389 with ldap_starttls)
    ldap_starttls: bool = False
    ldap_ca_file: str = ""  # CA bundle for the directory's certificate
    ldap_bind_dn: str = ""  # service account used to look users up
    ldap_bind_password: str = ""
    ldap_user_base: str = ""  # e.g. OU=Users,DC=hospital,DC=local
    ldap_user_filter: str = "(&(objectClass=user)(sAMAccountName={username}))"
    ldap_group_admin: str = ""  # group DNs mapped to roles; a user in none of them cannot sign in
    ldap_group_physicist: str = ""
    ldap_group_technologist: str = ""
    ldap_group_viewer: str = ""
    ldap_group_consultant: str = ""  # v0.17: outside consulting physicists (e.g. CN=DoseTrack-Consultants)
    ldap_nested_groups: bool = True  # AD: resolve nested membership (LDAP_MATCHING_RULE_IN_CHAIN)
    allow_local_login: bool = True  # keep local accounts (break-glass admin) alongside LDAP

    # Security hardening
    session_idle_timeout_min: int = 30
    login_max_failures: int = 5
    login_lockout_min: int = 15

    # Remote consulting (v0.17). The consultant signs in through the hospital's own VPN or virtual desktop; this
    # server never opens to the internet. Leave consultant_networks empty to allow any internal address.
    consultant_networks: str = ""  # comma-separated CIDRs the consultant role may use, e.g. the VPN pool 10.8.0.0/16
    consultant_idle_timeout_min: int = 15  # consultants are signed out sooner than staff
    trusted_proxies: str = ""  # reverse proxies whose X-Forwarded-For is believed (comma-separated IPs/CIDRs)
    consult_digest_allowed: bool = True  # IT can set false to forbid the outbound digest whatever the app says
    consult_digest_check_minutes: int = 5  # how often the scheduler looks whether a digest is due (0 = off)

    # Notifications
    # Letters / reports
    facility_name: str = "Our Hospital"
    facility_department: str = "Department of Radiology"
    physics_contact: str = "Medical Physics, ext. 0000"
    skin_followup_contact: str = "your doctor's office"
    # SSDE: accept CT images (forwarded or retrieved from PACS) to measure water-equivalent diameter
    organ_dose_provider: str = "icrp-ref"  # icrp-ref (built in) | ncict (needs a licensed install)
    wed_from_images: bool = False
    keep_localizers: bool = True  # keep a reduced topogram / scout to show behind the scan range (needs CT images)
    localizer_keep_days: int = 90  # the picture is deleted this long after it arrived; 0 = keep with the study
    pacs_fetch_wed_images: bool = False  # retrieve sample CT slices to measure size (WED) and image noise
    iq_images_per_series: int = 5  # slices sampled per series for global noise (1 = size only)
    iq_max_series: int = 3  # diagnostic axial series sampled per exam (global noise uses the best one)
    # v0.16: units that send no dose report
    image_dose_fallback: bool = True  # read CTDIvol etc. from CT image headers (first/last image per series)
    dose_screens: bool = True  # keep dose screen images (secondary captures) for template OCR until confirmed
    fallback_wait_hours: int = 2  # wait this long after the exam for a dose report before using the fallbacks
    tesseract_cmd: str = "tesseract"  # local OCR engine (apt install tesseract-ocr); nothing leaves the server
    fallback_sweep_minutes: int = 5  # finish pushed image-header studies, delete old screen images (0 = off)
    screen_keep_days: int = 30  # unconfirmed dose screen images are deleted after this many days (values kept)
    drift_check_hours: int = 24  # how often the CT protocol drift check runs (0 = off)
    utilization_open_hours: int = 24  # staffed scanner hours per day, for utilization %

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    smtp_from: str = "dosetrack@localhost"
    notify_emails: str = ""  # comma-separated recipients
    webhook_url: str = ""  # e.g. Teams/Slack incoming webhook
    notify_min_severity: str = "warning"  # notice | warning | critical
    notify_include_phi: bool = False  # include patient name/ID in notifications
    # Alert hygiene (v0.13)
    notify_emails_physicist: str = ""  # comma-separated; falls back to notify_emails
    notify_emails_technologist: str = ""  # comma-separated; empty = technologists are not e-mailed
    digest_hour: int = 7  # local hour for the daily alert digest; -1 = off
    alert_target_per_100: float = 1.0  # target interrupting alerts per 100 exams (fatigue dashboard)
    report_day: int = 2  # day of the month the monthly report is drafted (annual: 15 January); -1 = off

    # Keep it internal (v0.9)
    airgap: bool = True  # block every outbound connection that is not to a private/internal address
    egress_allow: str = ""  # extra hosts or CIDRs allowed in air-gapped mode, comma-separated
    log_to_file: bool = True  # data/logs/dosetrack.log (rotated), included de-identified in diagnostic bundles
    backup_dir: str = ""  # where `dosetrack backup` writes; default data/backups
    backup_max_age_hours: int = 26  # health check warns when the newest backup is older
    health_check_minutes: int = 15  # background health check (0 = off)
    selftest_on_startup: bool = True  # run the self-test once the first time each new version starts
    silent_scanner_hours: int = 48  # a scanner that usually sends reports and has sent none for this long
    disk_warn_percent: float = 10.0  # free space on the data disk
    update_trusted_keys: str = ""  # PEM file with the Ed25519 public key(s) allowed to sign update packages
    summary_min_cell: int = 11  # monthly summary: counts below this are shown as "<11"

    @property
    def allowed_aes(self) -> set[str]:
        return {a.strip() for a in self.scp_allowed_aes.split(",") if a.strip()}

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "rdsr"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backup_path(self) -> Path:
        return Path(self.backup_dir) if self.backup_dir else self.data_dir / "backups"


@lru_cache
def get_settings() -> Settings:
    return Settings()
