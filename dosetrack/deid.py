"""De-identification for anything that leaves the site: diagnostic bundles, monthly summaries, sample reports.

Text (logs, error details, audit entries)
  * Every patient name, patient ID, accession number, Study/SOP Instance UID and staff name known to this
    database is replaced by a keyed token, e.g. PT-3f9a1c0b. Tokens are keyed on the database row, not on the
    identifier, and the key never leaves the server: the site can turn a token back into a patient or study
    (`dosetrack diag-lookup PT-3f9a1c0b`), the recipient cannot.
  * Anything that looks like a DICOM UID, an e-mail address or a phone number is tokenised the same way.
  * Every date is moved back by the same whole number of weeks, chosen at random for each bundle and not
    recorded anywhere. Times of day, intervals and weekdays are kept, so timing problems can still be diagnosed.

DICOM dose reports (PS3.15 Annex E)
  Basic Application Level Confidentiality Profile with the options Clean Descriptors (113105), Retain
  Longitudinal Temporal Information with Modified Dates (113107), Retain Patient Characteristics (113108:
  sex, age, size, weight) and Retain Device Identity (113109: needed to reproduce device-specific parsing).
  Private attributes are removed; UIDs are replaced by keyed 2.25 UIDs (consistent within the bundle).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import random
import re
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path

from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

# ---------------------------------------------------------------------------------------------- key / tokens


def site_key() -> bytes:
    """Per-install secret (data/diag.key, created on first use). Never included in any export."""
    from .config import get_settings

    p = Path(get_settings().data_dir) / "diag.key"
    if p.exists():
        return bytes.fromhex(p.read_text().strip())
    p.parent.mkdir(parents=True, exist_ok=True)
    k = secrets.token_bytes(32)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(k.hex())
    return k


def token(key: bytes, kind: str, value: str, n: int = 8) -> str:
    return f"{kind}-" + hmac.new(key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()[:n]


def token_uid(key: bytes, uid: str) -> str:
    d = hmac.new(key, f"UID:{uid}".encode(), hashlib.sha256).digest()[:16]
    return "2.25." + str(int.from_bytes(d, "big"))


# -------------------------------------------------------------------------------------------- text scrubber

_UID_RE = re.compile(r"(?<![\d.])(?:[0-2])(?:\.\d+){4,}(?![\d.])")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-])?\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?!\d)")
_ISO_RE = re.compile(r"(?<!\d)((?:19|20)\d\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)")
_DA_RE = re.compile(r"(?<![\d.])((?:19|20)\d\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?=\d{0,6}(?:\.\d+)?(?![\d.]))")
_US_RE = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])/((?:19|20)\d\d)(?!\d)")


class Scrubber:
    """Replaces identifiers in free text with keyed tokens and shifts dates by a fixed number of weeks."""

    def __init__(self, key: bytes | None = None, shift_days: int | None = None):
        self.key = key or site_key()
        self.shift_days = shift_days if shift_days is not None else -7 * random.SystemRandom().randint(26, 156)
        self.literals: dict[str, str] = {}
        self._re: re.Pattern | None = None

    # -- identifiers known to the database. The token is keyed on the database row (``ref``), not on the
    # identifier itself, so it is not derived from information about the patient (HIPAA 164.514(c)).
    def add(self, kind: str, value: str | None, ref: object | None = None) -> None:
        if not value:
            return
        v = str(value).strip()
        if len(v) < 3:
            return
        tok = token(self.key, kind, str(ref if ref is not None else v))
        self.literals[v] = tok
        if "^" in v:  # DICOM PN "LAST^FIRST^MIDDLE": also catch "First Last" and "Last, First"
            parts = [p.strip() for p in v.split("^") if p.strip()]
            if len(parts) >= 2:
                for form in (f"{parts[1]} {parts[0]}", f"{parts[0]}, {parts[1]}", f"{parts[0]} {parts[1]}",
                             " ".join(parts)):
                    self.literals[form] = tok
        self._re = None

    def ref(self, kind: str, ref: object | None) -> str | None:
        """Token for a database row (e.g. a study id in an export)."""
        return None if ref is None else token(self.key, kind, str(ref))

    def load_from_db(self, session) -> "Scrubber":
        from sqlalchemy import select

        from .models import Patient, ReceivedObject, Study, User

        for rid, pid, name in session.execute(select(Patient.id, Patient.patient_id, Patient.name)):
            self.add("PT", pid, rid)
            self.add("PT", name, rid)
        for sid, acc, uid, perf, op, ref in session.execute(select(
                Study.id, Study.accession_number, Study.study_instance_uid, Study.performing_physician,
                Study.operator, Study.referring_physician)):
            self.add("ST", acc, sid)
            self.add("ST", uid, sid)
            for n in (perf, op, ref):
                self.add("STAFF", n)
        for rid, sop in session.execute(select(ReceivedObject.id, ReceivedObject.sop_instance_uid)):
            self.add("OBJ", sop, rid)
        for uid_, un, fn, em in session.execute(select(User.id, User.username, User.full_name, User.email)):
            self.add("USER", un, uid_)
            self.add("USER", fn, uid_)
            self.add("USER", em, uid_)
        return self

    def _pattern(self) -> re.Pattern | None:
        if self._re is None and self.literals:
            alts = sorted(self.literals, key=len, reverse=True)
            self._re = re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(a) for a in alts) + r")(?![\w])")
        return self._re

    # -- dates
    def shift_date(self, d: date) -> date:
        return d + timedelta(days=self.shift_days)

    def _iso(self, m):
        try:
            d = self.shift_date(date(int(m[1]), int(m[2]), int(m[3])))
        except ValueError:
            return m[0]
        return d.isoformat()

    def _da(self, m):
        try:
            d = self.shift_date(date(int(m[1]), int(m[2]), int(m[3])))
        except ValueError:
            return m[0]
        return d.strftime("%Y%m%d")

    def _us(self, m):
        try:
            d = self.shift_date(date(int(m[3]), int(m[1]), int(m[2])))
        except ValueError:
            return m[0]
        return f"{d.month:02d}/{d.day:02d}/{d.year}"

    def text(self, s: str | None) -> str:
        if not s:
            return s or ""
        pat = self._pattern()
        if pat is not None:
            s = pat.sub(lambda m: self.literals[m[0]], s)
        s = _UID_RE.sub(lambda m: token(self.key, "UID", m[0]), s)
        s = _EMAIL_RE.sub(lambda m: token(self.key, "EMAIL", m[0]), s)
        s = _PHONE_RE.sub(lambda m: token(self.key, "TEL", m[0]), s)
        s = _ISO_RE.sub(self._iso, s)
        s = _DA_RE.sub(self._da, s)
        s = _US_RE.sub(self._us, s)
        return s

    def dt(self, d: datetime | date | None) -> str | None:
        if d is None:
            return None
        if isinstance(d, datetime):
            return (d + timedelta(days=self.shift_days)).isoformat(timespec="seconds")
        return self.shift_date(d).isoformat()


def lookup(tok: str, session) -> list[str]:
    """What a token in a bundle refers to (site-side only: needs the site key, which never leaves the server)."""
    from sqlalchemy import select

    from .models import Patient, ReceivedObject, Study, User

    key, tok = site_key(), tok.strip()
    kind = tok.split("-", 1)[0]
    out = []
    if kind == "PT":
        for p in session.scalars(select(Patient)):
            if token(key, "PT", str(p.id)) == tok:
                out.append(f"patient {p.patient_id} ({p.name or 'no name'}), patient page /patients/{p.id}")
    elif kind == "ST":
        for sid, acc in session.execute(select(Study.id, Study.accession_number)):
            if token(key, "ST", str(sid)) == tok:
                out.append(f"study /studies/{sid} (accession {acc or '-'})")
    elif kind == "OBJ":
        for rid, sop, path in session.execute(select(ReceivedObject.id, ReceivedObject.sop_instance_uid,
                                                     ReceivedObject.path)):
            if token(key, "OBJ", str(rid)) == tok:
                out.append(f"received object #{rid} SOP {sop} file {path or '-'}")
    elif kind == "USER":
        for uid_, un in session.execute(select(User.id, User.username)):
            if token(key, "USER", str(uid_)) == tok:
                out.append(f"user {un}")
    if not out:  # tokens made from the value itself (UIDs, staff names, e-mail found only in text)
        sc = Scrubber(key=key, shift_days=0).load_from_db(session)
        out = sorted(v for v, t in sc.literals.items() if t == tok)
    return out


# --------------------------------------------------------------------------------------- DICOM (PS3.15 E.1)

# Removed (X) or emptied (Z). Tags kept on purpose: sex, age, size, weight (113108); manufacturer, model,
# station name, device serial number (113109); descriptions are kept after cleaning (113105).
_REMOVE = {
    "PatientBirthDate", "PatientBirthTime", "OtherPatientIDs", "OtherPatientNames", "OtherPatientIDsSequence",
    "PatientAddress", "PatientTelephoneNumbers", "PatientMotherBirthName", "MedicalRecordLocator",
    "EthnicGroup", "Occupation", "AdditionalPatientHistory", "PatientComments", "IssuerOfPatientID",
    "IssuerOfPatientIDQualifiersSequence", "PatientBirthName", "MilitaryRank", "BranchOfService",
    "PatientInsurancePlanCodeSequence", "PatientReligiousPreference", "RegionOfResidence", "CountryOfResidence",
    "PerformingPhysicianName", "PerformingPhysicianIdentificationSequence", "OperatorsName",
    "OperatorIdentificationSequence", "NameOfPhysiciansReadingStudy", "PhysiciansOfRecord",
    "PhysiciansOfRecordIdentificationSequence", "RequestingPhysician", "ReferringPhysicianAddress",
    "ReferringPhysicianTelephoneNumbers", "ReferringPhysicianIdentificationSequence", "InstitutionName",
    "InstitutionAddress", "InstitutionalDepartmentName", "InstitutionCodeSequence", "RequestAttributesSequence",
    "ReferencedPatientSequence", "ReferencedPerformedProcedureStepSequence", "PerformedProcedureStepID",
    "PerformedProcedureStepDescription", "ScheduledProcedureStepID", "RequestedProcedureID", "AdmissionID",
    "AdmittingDiagnosesDescription", "AdmittingDiagnosesCodeSequence", "CurrentPatientLocation",
    "PatientState", "ResponsibleOrganization", "ResponsiblePerson", "IssuerOfAdmissionIDSequence",
    "AuthorObserverSequence", "ParticipantSequence", "VerifyingObserverSequence", "VerifyingOrganization",
    "ReferencedRequestSequence", "OrderPlacerIdentifierSequence", "OrderFillerIdentifierSequence",
    "StudyComments", "ImageComments", "DeviceUID",
}
_EMPTY = {"StudyID", "ReferringPhysicianName", "PatientBirthDate"}
_KEEP_UIDS = {"SOPClassUID", "MediaStorageSOPClassUID", "TransferSyntaxUID", "ReferencedSOPClassUID",
              "ImplementationClassUID", "CodingSchemeUID", "ContextGroupExtensionCreatorUID",
              "MappingResourceUID", "TemplateExtensionCreatorUID"}
_KEEP_TEXT = {"DeviceSerialNumber", "StationName", "Manufacturer", "ManufacturerModelName", "SoftwareVersions",
              "PatientSex", "PatientAge", "PatientSize", "PatientWeight", "CodeValue", "CodingSchemeDesignator",
              "CodingSchemeVersion", "CodeMeaning", "Modality", "ValueType", "RelationshipType",
              "ContinuityOfContent", "CompletionFlag", "VerificationFlag", "SpecificCharacterSet",
              "MappingResource", "TemplateIdentifier"}
# SR content items whose TEXT value is removed (location / organisation of the observer)
_BLANK_CONCEPTS = {"121009", "121017", "121010", "113871", "113873"}


def _shift_da(v: str, days: int) -> str:
    try:
        d = datetime.strptime(v[:8], "%Y%m%d").date() + timedelta(days=days)
    except ValueError:
        return ""
    return d.strftime("%Y%m%d")


def _shift_dt(v: str, days: int) -> str:
    if len(v) < 8:
        return ""
    return _shift_da(v[:8], days) + v[8:]


def deidentify_dataset(ds: Dataset, sc: Scrubber, patient_ref: object | None = None) -> Dataset:
    """De-identify an RDSR in place (PS3.15 Basic Profile + options 113105/113107/113108/113109)."""
    pid = str(ds.get("PatientID", "") or "")
    key = sc.key
    pt_tok = token(key, "PT", str(patient_ref if patient_ref is not None else pid))

    def walk(d: Dataset):
        for elem in list(d):
            kw = elem.keyword
            if elem.tag.is_private:
                del d[elem.tag]
                continue
            if kw in _REMOVE and kw not in _EMPTY:
                del d[elem.tag]
                continue
            if kw in _EMPTY:
                elem.value = ""
                continue
            if elem.VR == "SQ":
                for item in elem.value:
                    walk(item)
                    cn = item.get("ConceptNameCodeSequence")
                    if (cn and item.get("ValueType") == "TEXT"
                            and str(cn[0].get("CodeValue", "")) in _BLANK_CONCEPTS):
                        item.TextValue = "REMOVED"
                continue
            if elem.value in (None, ""):
                continue
            if elem.VR == "UI":
                if kw in _KEEP_UIDS or str(elem.value).startswith("1.2.840.10008."):
                    continue
                if elem.VM > 1:
                    elem.value = [token_uid(key, str(u)) for u in elem.value]
                else:
                    elem.value = token_uid(key, str(elem.value))
            elif elem.VR == "PN":
                elem.value = "ANONYMOUS" if kw != "PatientName" else f"ANON^{pt_tok}"
            elif elem.VR == "DA":
                elem.value = _shift_da(str(elem.value), sc.shift_days)
            elif elem.VR == "DT":
                elem.value = _shift_dt(str(elem.value), sc.shift_days)
            elif elem.VR in ("LO", "SH", "LT", "ST", "UT", "UC") and kw not in _KEEP_TEXT:
                if elem.VM > 1:
                    elem.value = [sc.text(str(x)) for x in elem.value]
                else:
                    elem.value = sc.text(str(elem.value))

    walk(ds)
    if hasattr(ds, "file_meta"):
        fm = ds.file_meta
        if "MediaStorageSOPInstanceUID" in fm:
            fm.MediaStorageSOPInstanceUID = token_uid(key, str(fm.MediaStorageSOPInstanceUID))
    ds.PatientID = pt_tok
    if "AccessionNumber" in ds and ds.AccessionNumber:
        ds.AccessionNumber = sc.literals.get(str(ds.AccessionNumber).strip()) or token(key, "ST", str(ds.AccessionNumber))
    ds.PatientIdentityRemoved = "YES"
    ds.DeidentificationMethod = "DoseTrack: PS3.15 Basic Profile + 113105/113107/113108/113109"
    codes = []
    for v, m in (("113100", "Basic Application Confidentiality Profile"), ("113105", "Clean Descriptors Option"),
                 ("113107", "Retain Longitudinal Temporal Information Modified Dates Option"),
                 ("113108", "Retain Patient Characteristics Option"), ("113109", "Retain Device Identity Option")):
        c = Dataset()
        c.CodeValue, c.CodingSchemeDesignator, c.CodeMeaning = v, "DCM", m
        codes.append(c)
    ds.DeidentificationMethodCodeSequence = Sequence(codes)
    return ds
