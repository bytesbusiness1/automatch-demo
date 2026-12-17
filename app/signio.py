"""Send a finance application and its documents to the Signio 3rd-party API.

Based on "Signio 3rd Party Generic One-way Integration Spec V1.3". Everything that changes between
the stage and production environments lives in environment variables (see .env.example), so going
live is a settings change, not a code change.

Privacy: this module never logs names, ID numbers or document contents. It logs only status codes
and Signio's reference numbers.
"""
from __future__ import annotations

import base64
import datetime
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import httpx

log = logging.getLogger("signio")

# ---------------------------------------------------------------- settings

STAGE_URL = "https://stage2.signio.co.za/SignioAPI/api/3rdParty"
XSD_VERSION = "1.0.0.2"          # taken from the spec's sample message
MAX_FILE_BYTES = 10 * 1024 * 1024  # the page already caps uploads at 10 MB


def _setting(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def enabled() -> bool:
    return _setting("SIGNIO_ENABLED", "false").lower() in {"1", "true", "yes"}


def _missing_settings() -> list[str]:
    needed = ["SIGNIO_USERNAME", "SIGNIO_PASSWORD", "SIGNIO_AUTH_TOKEN", "SIGNIO_THIRD_PARTY_CODE"]
    return [n for n in needed if not _setting(n)]


# Document keys used by static/finance-check.html -> Signio "supportingDocstype" values
# (values come from the spec's attached document-type list).
DOC_TYPES = {
    "id": "IDBOOK",
    "licence": "DRIVERSLICENSE",
    "address": "PROOFOFRESIDENCE",
    "statements": "BANKSTATEMENTS",
    "payslip": "PAYSLIP",
    "quote": "FINANCEQUOTE",
    "tradein": "SETTLEMENTQUOTE",
}

# Signio only takes PDF, PNG and JPEG (a CSV bank statement cannot be sent).
_MAGIC = [(b"%PDF-", "PDF"), (b"\x89PNG\r\n\x1a\n", "PNG"), (b"\xff\xd8\xff", "JPEG")]

# The "Repayment Period" list in the spec stops at 72 months.
REPAYMENT_MONTHS = {6, 12, 18, 24, 30, 36, 42, 48, 54, 60, 72}


class SubmissionError(Exception):
    """A problem the person using the page can fix (shown to them as-is)."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- validation

def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return total % 10 == 0


def _name(value: object, label: str, lo: int, hi: int) -> str:
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    if not (lo <= len(s) <= hi):
        raise SubmissionError(f"{label} must be {lo} to {hi} characters.")
    return s


def _money(value: object, label: str) -> float:
    try:
        x = float(value or 0)
    except (TypeError, ValueError):
        raise SubmissionError(f"{label} must be a number.")
    if x < 0 or x > 99_999_999:
        raise SubmissionError(f"{label} is out of range.")
    return round(x, 2)


def _fmt(x: float) -> str:
    return f"{x:.2f}"


# ---------------------------------------------------------------- application XML

def build_application_xml(app: dict) -> str:
    """Turn the page's figures into the <signioPackage> message from section 5 of the spec."""
    first = _name(app.get("first_name"), "First name", 3, 28)
    middle = _name(app.get("middle_name"), "Middle name", 3, 27)
    surname = _name(app.get("surname"), "Surname", 3, 55)

    id_number = re.sub(r"\s", "", str(app.get("id_number") or ""))
    if not (re.fullmatch(r"\d{13}", id_number) and _luhn_ok(id_number)):
        raise SubmissionError("The ID number is not a valid 13-digit South African ID number.")

    net, gross = _money(app.get("net"), "Take-home pay"), _money(app.get("gross"), "Gross pay")
    debt = _money(app.get("debt"), "Other monthly instalments")
    price, deposit = _money(app.get("price"), "Vehicle price"), _money(app.get("deposit"), "Deposit")
    trade_in, settle = _money(app.get("trade_in"), "Trade-in value"), _money(app.get("settlement"), "Settlement")
    financed = max(0.0, price - deposit - trade_in + settle)  # same formula as the page

    try:
        term = int(app.get("term"))
        rate = float(app.get("rate"))
    except (TypeError, ValueError):
        raise SubmissionError("Term and interest rate are required.")
    if term not in REPAYMENT_MONTHS:
        raise SubmissionError(f"Signio does not accept a {term}-month term. Choose 72 months or fewer.")
    if not 0 <= rate <= 40:
        raise SubmissionError("Interest rate must be between 0 and 40.")

    # Optional extras. A value is only sent when it was filled in.
    extras: list[tuple[str, str]] = []
    km = re.sub(r"[\s,]", "", str(app.get("km") or ""))
    if km:
        if not (km.isdigit() and len(km) <= 7):
            raise SubmissionError("Odometer reading must be a whole number of up to 7 digits.")
        extras.append(("kilometerReading", str(int(km))))
    work_phone = re.sub(r"[\s\-()]", "", str(app.get("work_phone") or ""))
    work_type = str(app.get("work_phone_type") or "").strip()
    if work_phone or work_type:
        if not re.fullmatch(r"\d{10}", work_phone):
            raise SubmissionError("Work phone number must be exactly 10 digits.")
        if work_type not in {"Land line", "Cell"}:
            raise SubmissionError("Choose whether the work phone number is a Land line or a Cell.")
        extras.append(("customerWorkPhoneNumber", work_phone))
        extras.append(("customerWorkPhoneNumberType", work_type))
        

    # Vehicle chosen on the page (all optional).
    vehicle = app.get("vehicle")
    if isinstance(vehicle, dict) and vehicle:
        def _text(x: object, limit: int) -> str:
            return re.sub(r"[^A-Za-z0-9 .\-/+()']", "", str(x or "")).strip().upper()[:limit]
        make = _text(vehicle.get("make"), 30)
        model = _text(f"{vehicle.get('model', '')} {vehicle.get('variant', '')}", 60)
        year = str(vehicle.get("year") or "")
        if not (make and model):
            raise SubmissionError("The chosen vehicle is missing its make or model.")
        if not (year.isdigit() and 1980 <= int(year) <= datetime.date.today().year + 1):
            raise SubmissionError("The chosen vehicle has an invalid year.")
        extras += [
            ("articleType", "Motor Vehicle"),
            ("articleCondition", "New" if vehicle.get("condition") == "New" else "Used"),
            ("articleUse", "Private"),
            ("make", make),
            ("model", model),
            ("yearOfFirstRegistration", year),
        ]
        colour = _text(vehicle.get("colour"), 30)
        if colour:
            extras.append(("articleColour", colour))

    # Date of birth, gender and nationality are printed inside every South African ID number.
    yy, mm, dd = int(id_number[0:2]), int(id_number[2:4]), int(id_number[4:6])
    year = 1900 + yy if yy > time.gmtime().tm_year % 100 else 2000 + yy
    try:
        datetime.date(year, mm, dd)
    except ValueError:
        raise SubmissionError("The birth date inside the ID number is not a real date.")
    dob = f"{year:04d}{mm:02d}{dd:02d}"
    gender = "Male" if int(id_number[6:10]) >= 5000 else "Female"

    fields: list[tuple[str, str]] = [
        ("thirdPartyVendorCode", _setting("SIGNIO_THIRD_PARTY_CODE")),
        ("customerFirstName", first),
        ("customerMiddleName", middle),
        ("customerSurname", surname),
        ("customerIdType", "South African Valid ID"),
        ("customerIdNumber", id_number),
        ("customerDateOfBirth", dob),
        ("customerGender", gender),
        ("sumIncomeCustomerGrossRemuneration", _fmt(gross)),
        ("addIncomeCustomerNetTakeHomePay", _fmt(net)),
        ("customerTotalMonthlyIncome", _fmt(net)),
        ("sumExpensesCustomerLoanRepayments", _fmt(debt)),
        ("purchasePriceIncludingVat", _fmt(price)),
        ("deposit", _fmt(deposit + trade_in)),  # "Total Deposit" (cash + trade-in) in the field list
        ("cashDeposit", _fmt(deposit)),         # also in the spec's sample message
        ("tradeInDeposit", _fmt(trade_in)),
        ("settleExistingInstallment", "Yes" if settle > 0 else "No"),
        ("settlementAmount", _fmt(settle)),
        ("purchasePrice", _fmt(financed)),  # "Financed Amount" in the field list
        ("repaymentPeriod", f"{term} Months"),
        ("interestRate", f"{rate:.2f}"),
        ("thirdPartyAppSource", (_setting("SIGNIO_APP_SOURCE", "AutoMatch"))[:15]),
        ("xsdVersion", XSD_VERSION),
    ] + extras

    MAPPINGS = {"customerWorkPhoneNumber": "170", "customerWorkPhoneNumberType": "null"}

    root = ET.Element("signioPackage")
    bundle = ET.SubElement(root, "dataBundle")
    for name, value in fields:
        attrs = {"formFieldName": name}
        if name in MAPPINGS:
            attrs["mapping"] = MAPPINGS[name]
        el = ET.SubElement(bundle, "field", attrs)
        el.text = value


# ---------------------------------------------------------------- HTTP

@dataclass
class DocResult:
    key: str
    doc_type: str
    ok: bool
    message: str


@dataclass
class SubmitResult:
    ok: bool
    message: str
    reference: str | None = None
    documents: list[DocResult] = field(default_factory=list)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=_setting("SIGNIO_BASE_URL", STAGE_URL).rstrip("/") + "/",
        auth=(_setting("SIGNIO_USERNAME"), _setting("SIGNIO_PASSWORD")),  # Basic Auth header
        headers={"X-Auth-Token": _setting("SIGNIO_AUTH_TOKEN")},
        timeout=httpx.Timeout(45.0, connect=15.0),
    )


def _error_text(resp: httpx.Response) -> str:
    try:
        r = resp.json().get("results") or resp.json()
        detail = r.get("error") or r.get("message")
        if detail:
            return f"Signio said: {detail}"
    except Exception:
        pass
    return f"Signio returned HTTP {resp.status_code}."


def sniff_file_kind(data: bytes) -> str | None:
    for magic, kind in _MAGIC:
        if data.startswith(magic):
            return kind
    return None


async def submit(app: dict, files: dict[str, tuple[str, bytes]]) -> SubmitResult:
    """Send the application, then each document. `files` maps a document key to (filename, bytes)."""
    if not enabled():
        raise SubmissionError("Sending to Signio is switched off on this server.", 503)
    missing = _missing_settings()
    if missing:
        raise SubmissionError("The server is missing Signio settings: " + ", ".join(missing), 503)

    xml_body = build_application_xml(app)  # validates before anything is sent
    id_number = re.sub(r"\s", "", str(app["id_number"]))

    async with _client() as client:
        try:
            resp = await client.post(
                "submit3rdPartyApplication", content=xml_body.encode("utf-8"),
                headers={"Content-Type": "application/xml"},
            )
        except httpx.HTTPError as e:
            log.warning("application request failed: %s", type(e).__name__)
            return SubmitResult(False, "Could not reach Signio. Try again in a minute.")
        log.info("application -> HTTP %s", resp.status_code)
        if resp.status_code != 200:
            return SubmitResult(False, _error_text(resp))
        try:
            reference = str(resp.json()["results"]["referenceNumber"])
        except Exception:
            reference = None
        result = SubmitResult(True, "Application accepted by Signio.", reference)

        for key, doc_type in DOC_TYPES.items():
            if key not in files:
                continue
            name, data = files[key]
            kind = sniff_file_kind(data)
            if kind is None:
                result.documents.append(DocResult(key, doc_type, False,
                                                  "Skipped. Signio only accepts PDF, PNG or JPEG files."))
                continue
            if len(data) > MAX_FILE_BYTES:
                result.documents.append(DocResult(key, doc_type, False, "Skipped. The file is over 10 MB."))
                continue
            payload = {
                "clientIdNumber": id_number,
                "thirdPartyId": _setting("SIGNIO_THIRD_PARTY_CODE"),
                "supportingDocstype": doc_type,
                "fileContent": base64.b64encode(data).decode("ascii"),  # one line, no breaks
            }
            try:
                r = await client.post("supportingDocument", json=payload)
            except httpx.HTTPError as e:
                log.warning("document %s failed: %s", doc_type, type(e).__name__)
                result.documents.append(DocResult(key, doc_type, False, "Could not reach Signio."))
                continue
            log.info("document %s -> HTTP %s", doc_type, r.status_code)
            if r.status_code == 200 and r.json().get("success") is True:
                result.documents.append(DocResult(key, doc_type, True, "Received."))
            else:
                result.documents.append(DocResult(key, doc_type, False, _error_text(r)))

        failed = [d for d in result.documents if not d.ok]
        if failed:
            result.message = (f"Application accepted, but {len(failed)} document(s) did not go through. "
                              "See the list below.")
        elif not result.documents:
            result.message = "Application accepted. No documents were attached."
        else:
            result.message = "Application and documents accepted by Signio."
        return result


# ---------------------------------------------------------------- simple abuse limit

_recent: list[float] = []


def check_rate_limit() -> None:
    """The page is public, so cap how often it can push to Signio with your credentials."""
    limit = int(_setting("SIGNIO_MAX_PER_HOUR", "20") or "20")
    now = time.time()
    _recent[:] = [t for t in _recent if now - t < 3600]
    if len(_recent) >= limit:
        raise SubmissionError("Too many submissions in the last hour. Try again later.", 429)
    _recent.append(now)
