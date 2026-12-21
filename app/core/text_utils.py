"""Text sanitization and cleaning utilities for ingested content."""

import math
import re
from urllib.parse import urlsplit, urlunsplit

# 1. Florence-2/VLM Location Tokens: e.g., <loc_150>, <loc_12>
# Matches <loc_integer> where integer has 1 to 4 digits
FLORENCE_LOC_PATTERN = re.compile(r"<loc_\d{1,4}>")

# 2. General Coordinate Arrays:
# Matches single or nested brackets enclosing only numbers, commas, periods, and whitespace.
# e.g., [100, 150, 200, 250] or [[100, 150], [200, 250]]
COORD_ARRAY_PATTERN = re.compile(r"\[\s*(?:\[[\s\d.,]+\]|[\s\d.,])+\s*\]")

# 3. HTML and XML tag pattern: e.g., <div>, </span>, <OD>, <OCR_WITH_REGION_AND_BOX>
# Matches any sequence starting with < and ending with > which doesn't contain > in between.
HTML_XML_TAG_PATTERN = re.compile(
    r"</?[a-zA-Z0-9_\-:]+(?:\s+[a-zA-Z0-9_\-:]+=(?:\"[^\"]*\"|'[^']*'|[^'\">\s]+))*\s*/?>"
)

# 4. Truncated trailing VLM/HTML tags pattern: matches incomplete tags cut off at the end of text
TRUNCATED_TAG_PATTERN = re.compile(r"<[a-zA-Z0-9_\-:/]*$")

# 5. Whitespace patterns
HORIZONTAL_WHITESPACE_PATTERN = re.compile(r"[ \t]+")
VERTICAL_WHITESPACE_PATTERN = re.compile(r"\s*\n\s*")

_SECRET_BOUND_LEFT = r"(?:^|(?<=[^a-zA-Z0-9]))"
_SECRET_BOUND_RIGHT = r"(?:$|(?=[^a-zA-Z0-9]))"

# 6. Centralized Secret & Credential Patterns
ENC_CREDENTIAL_PATTERN = re.compile(r"\benc:[^\s,;'\"]*|enc:[^\s,;'\"]*")
KEY_VALUE_SECRET_PATTERN = re.compile(
    r"(?i)\b(password|passwd|secret|api_key|apikey|access_token|auth_token)\s*=\s*[^\s,;'\"]+"
)
URL_USERINFO_PATTERN = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)(?!\[REDACTED(?:_SECRET)?\]@)([^\s/'\"<>?#]+)@"
)

SECRET_KEY_PATTERNS = [
    # Stripe / General sk_ live or test keys
    re.compile(
        _SECRET_BOUND_LEFT + r"sk_(?:live|test)_[a-zA-Z0-9]{20,}" + _SECRET_BOUND_RIGHT
    ),
    # GitHub Tokens (ghp_, gho_, ghu_, ghs_, ghr_)
    re.compile(
        _SECRET_BOUND_LEFT + r"gh[pousr]_[a-zA-Z0-9]{20,}" + _SECRET_BOUND_RIGHT
    ),
    # AWS Access Key ID (AKIA or ASIA followed by 16 alphanumeric characters)
    re.compile(_SECRET_BOUND_LEFT + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _SECRET_BOUND_RIGHT),
    # AWS Secret Access Key or generic secret key key-value pairs
    re.compile(
        _SECRET_BOUND_LEFT
        + r"(?:aws_secret_access_key|api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*[a-zA-Z0-9_\-/+=]{16,}"
        + _SECRET_BOUND_RIGHT,
        re.IGNORECASE,
    ),
    # Mailgun / Generic API key format (e.g. key-3ax6...)
    re.compile(_SECRET_BOUND_LEFT + r"key-[a-zA-Z0-9]{32}" + _SECRET_BOUND_RIGHT),
    # Generic sk_ key format
    re.compile(_SECRET_BOUND_LEFT + r"sk_[a-zA-Z0-9_]{20,}" + _SECRET_BOUND_RIGHT),
]

BEARER_TOKEN_PATTERN = re.compile(
    _SECRET_BOUND_LEFT
    + r"Bearer[\s_]+(?:eyJ[a-zA-Z0-9\-_=]+\.eyJ[a-zA-Z0-9\-_=]+\.[a-zA-Z0-9\-_=]{43,88}?|[a-zA-Z0-9_\-\.=]{16,})"
    + _SECRET_BOUND_RIGHT,
    re.IGNORECASE,
)
JWT_PATTERN = re.compile(
    _SECRET_BOUND_LEFT
    + r"eyJ[a-zA-Z0-9\-_=]+\.eyJ[a-zA-Z0-9\-_=]+\.[a-zA-Z0-9\-_=]{43,88}?"
    + _SECRET_BOUND_RIGHT
)
PRIVATE_KEY_PATTERN = re.compile(
    r"-----BEGIN\s+(?:[A-Z0-9_-]+\s+)?PRIVATE\s+KEY-----[\s\S]*?-----END\s+(?:[A-Z0-9_-]+\s+)?PRIVATE\s+KEY-----|"
    r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+)?PRIVATE\s+KEY-----",
    re.IGNORECASE,
)
SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
CREDIT_CARD_PATTERN = re.compile(r"\b(?:\d[ -]*?){13,16}\b")
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
)
EMAIL_PATTERN = re.compile(
    _SECRET_BOUND_LEFT
    + r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    + _SECRET_BOUND_RIGHT
)
MEDICAL_ID_PATTERN = re.compile(
    r"(?i)"
    + _SECRET_BOUND_LEFT
    + r"(?:MRN|PATIENT[ _-]?ID|SUBJECT[ _-]?ID|MED[ _-]?REC|HCID)[ _-]?#?:?\s*[A-Za-z0-9-]+"
    + _SECRET_BOUND_RIGHT
)
PATIENT_SUBJECT_ID_PATTERN = re.compile(
    r"(?i)" + _SECRET_BOUND_LEFT + r"(?:PATIENT|SUBJECT)[ _-]?\d+" + _SECRET_BOUND_RIGHT
)
CLINICAL_PII_PATTERN = re.compile(
    r"(?i)(Confidential Medical Report|Subject \d+|Diagnosis:[^\n]*)"
)
_LABELED_PERSON_NAME_PATTERN = re.compile(
    r"(?i:\b(?:Patient(?:\s+Name)?|Full\s+Name|Legal\s+Name|First\s+Name|Last\s+Name|"
    r"Clinician(?:\s+Name)?|Physician(?:\s+Name)?|Doctor(?:\s+Name)?|Provider(?:\s+Name)?|"
    r"Attending(?:\s+Physician)?|Ordering\s+Physician|Referring\s+Physician|"
    r"Primary\s+Care\s+Provider|Nurse(?:\s+Name)?|Caregiver(?:\s+Name)?|"
    r"Next\s+of\s+Kin|Emergency\s+Contact|Guardian(?:\s+Name)?|Subscriber(?:\s+Name)?|"
    r"Member\s+Name|Claimant(?:\s+Name)?|Insured(?:\s+Name)?|Beneficiary(?:\s+Name)?|"
    r"Subject\s+Name)\s*[:\-]\s*(?:Dr\.?\s+)?)"
    r"[A-Za-z][a-zA-Z'\-]+(?:\s+[A-Za-z]\.?)?(?:\s+[A-Za-z][a-zA-Z'\-]+){0,3}"
    r"|"
    r"(?<!Folder )(?<!File )(?<!Document )(?<!Category )(?<!Rule )(?<!Policy )"
    r"(?<!Study )(?<!Protocol )(?<!Project )(?<!Company )(?<!Vendor )(?<!Account )"
    r"(?i:\bName\s*:\s*(?:Dr\.?\s+)?)"
    r"[A-Z][a-zA-Z'\-]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-zA-Z'\-]+){1,2}"
)
_UNLABELED_CLINICAL_NAME_PATTERN = re.compile(
    r"(?i:\bPatient)\s+[A-Z][a-z'\-]+\s+[A-Z][a-z'\-]+(?:\s+[A-Z][a-z'\-]+)?"
    r"|"
    r"\bDr\.?\s+[A-Z][a-z'\-]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z'\-]+){0,2}"
    r"(?:,\s*(?:M\.?D\.?|D\.?O\.?|Ph\.?D\.?|N\.?P\.?|P\.?A\.?|R\.?N\.?))?"
)
_DOB_PATTERN = re.compile(
    r"(?i)\b(?:DOB|Date\s+of\s+Birth|Birth\s*Date)\s*[:\-]?\s*"
    r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|"
    r"[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})"
)
_LABELED_DIAGNOSIS_CLAUSE_PATTERN = re.compile(
    r"(?i)\b(?:(?:Primary|Secondary|Admitting|Discharge|Clinical)\s+Diagnos(?:is|es)"
    r"|Diagnoses|Assessment|(?:Clinical\s+)?Impression|Chief\s+Complaint|ICD-?(?:9|10))"
    r"\s*[:\-]\s*[^\n|;]+"
)
_CLINICAL_DIAGNOSIS_TERM_PATTERN = re.compile(
    r"(?i)\b(?:"
    r"type\s+[12]\s+diabetes(?:\s+mellitus)?|diabetes(?:\s+mellitus)?|"
    r"hypertension|hypotension|hyperlipidemia|hypercholesterolemia|"
    r"hypothyroidism|hyperthyroidism|asthma|copd|pneumonia|bronchitis|sinusitis|"
    r"carcinoma|melanoma|leukemia|lymphoma|sarcoma|adenocarcinoma|glioblastoma|"
    r"myocardial\s+infarction|atrial\s+fibrillation|arrhythmia|tachycardia|bradycardia|"
    r"congestive\s+heart\s+failure|angina|aneurysm|thrombosis|embolism|stroke|"
    r"epilepsy|seizure|migraine|neuropathy|alzheimer(?:'s)?|parkinson(?:'s)?|"
    r"schizophrenia|bipolar\s+disorder|major\s+depressive\s+disorder|depression|anxiety\s+disorder|"
    r"arthritis|osteoarthritis|rheumatoid\s+arthritis|osteoporosis|fibromyalgia|"
    r"anemia|hepatitis|cirrhosis|pancreatitis|appendicitis|gastritis|colitis|crohn(?:'s)?|"
    r"nephropathy|retinopathy|chronic\s+kidney\s+disease|renal\s+failure|"
    r"dermatitis|psoriasis|eczema|tuberculosis|sepsis|hiv|aids|"
    r"chemotherapy|radiotherapy"
    r")\b"
)
_LABELED_MEDICATION_CLAUSE_PATTERN = re.compile(
    r"(?i)\b(?:(?:Active|Current|Discharge|Prescribed)\s+)?(?:Medications?|Meds|Rx|Prescriptions?|Dosage|Regimen)"
    r"\s*[:\-]\s*[^\n|;]+"
)
_MEDICATION_DOSAGE_PATTERN = re.compile(
    r"(?i)\b[A-Za-z][a-zA-Z\-]{2,24}\s+\d+(?:\.\d+)?\s*(?:mg|mcg|mL|ml|IU|units?)\b"
    r"(?:\s+(?:PO|IV|IM|SC|SQ|QD|BID|TID|QID|PRN|daily|once\s+daily|twice\s+daily|every\s+\d+\s+hours?))?"
)
_CLINICAL_MEDICATION_TERM_PATTERN = re.compile(
    r"(?i)\b(?:"
    r"metformin|lisinopril|atorvastatin|amlodipine|omeprazole|losartan|albuterol|"
    r"gabapentin|hydrochlorothiazide|sertraline|simvastatin|levothyroxine|"
    r"azithromycin|amoxicillin|prednisone|ibuprofen|acetaminophen|insulin|"
    r"warfarin|apixaban|clopidogrel|furosemide|metoprolol|carvedilol|"
    r"fluoxetine|escitalopram|duloxetine|alprazolam|lorazepam|oxycodone|"
    r"hydrocodone|tramadol|morphine|fentanyl|semaglutide|ozempic|eliquis|"
    r"xarelto|lipitor|zoloft|prozac|lexapro|xanax|adderall|ritalin|humira|keytruda"
    r")\b"
)
_FILENAME_NON_NAME_WORDS = (
    r"(?:lab|labs|results?|reports?|summary|summaries|notes?|charts?|records?|"
    r"forms?|files?|documents?|docs?|scans?|intake|visits?|billing|invoices?|"
    r"statements?|consent|orders?|history|info|information|data|health|"
    r"healthcare|medical|clinical|care|portal|profile|details?|lists?|logs?|"
    r"exports?|backups?|archives?|templates?|samples?|tests?|demos?|examples?|"
    r"guides?|manuals?|polic(?:y|ies)|protocols?|schedules?|appointments?|"
    r"discharge|admission|referrals?|insurance|claims?|privacy|rights|"
    r"handbook|directory|roster|registry|index|overview|metrics|analytics|"
    r"stats|statistics|survey|feedback|questionnaire|checklists?|assessments?|"
    r"evaluations?|screening|monitoring|tracking|status|updates?|reviews?|"
    r"audits?|compliance|confidential|sensitive|private|redacted|protected|id)"
)
_FILENAME_CLINICAL_PII_PATTERN = re.compile(
    r"(?i)"
    + _SECRET_BOUND_LEFT
    + r"(?:"
    + r"(?:patient|clinician|physician|doctor|dr)[._:\-\s]+(?:(?!"
    + _FILENAME_NON_NAME_WORDS
    + r"(?![a-z]))[a-z]+(?:[ _\-](?!"
    + _FILENAME_NON_NAME_WORDS
    + r"(?![a-z]))[a-z]+){0,2})"
    + r"|"
    + r"(?:diagnosis|medication|rx|prescribed)[ _:\-]+(?:(?!"
    + _FILENAME_NON_NAME_WORDS
    + r"(?![a-z]))[a-z0-9]+(?:[ _\-](?!"
    + _FILENAME_NON_NAME_WORDS
    + r"(?![a-z]))[a-z0-9]+){0,3})"
    + r")"
    + _SECRET_BOUND_RIGHT
)
_ALPHA_WORD_RE = re.compile(r"[a-z]+")
_EXTENDED_PHI_TRIGGER_WORDS = frozenset(
    {
        "patient",
        "clinician",
        "physician",
        "doctor",
        "provider",
        "attending",
        "nurse",
        "caregiver",
        "kin",
        "emergency",
        "guardian",
        "subscriber",
        "member",
        "claimant",
        "insured",
        "beneficiary",
        "subject",
        "name",
        "dr",
        "dob",
        "birth",
        "birthdate",
        "diagnosis",
        "diagnoses",
        "assessment",
        "impression",
        "complaint",
        "icd",
        "medication",
        "medications",
        "meds",
        "rx",
        "prescription",
        "prescriptions",
        "prescribed",
        "dosage",
        "regimen",
        "mg",
        "mcg",
        "ml",
        "iu",
        "unit",
        "units",
        "diabetes",
        "mellitus",
        "hypertension",
        "hypotension",
        "hyperlipidemia",
        "hypercholesterolemia",
        "hypothyroidism",
        "hyperthyroidism",
        "asthma",
        "copd",
        "pneumonia",
        "bronchitis",
        "sinusitis",
        "carcinoma",
        "melanoma",
        "leukemia",
        "lymphoma",
        "sarcoma",
        "adenocarcinoma",
        "glioblastoma",
        "infarction",
        "fibrillation",
        "arrhythmia",
        "tachycardia",
        "bradycardia",
        "angina",
        "aneurysm",
        "thrombosis",
        "embolism",
        "stroke",
        "epilepsy",
        "seizure",
        "migraine",
        "neuropathy",
        "alzheimer",
        "parkinson",
        "schizophrenia",
        "bipolar",
        "depression",
        "depressive",
        "anxiety",
        "arthritis",
        "osteoarthritis",
        "osteoporosis",
        "fibromyalgia",
        "anemia",
        "hepatitis",
        "cirrhosis",
        "pancreatitis",
        "appendicitis",
        "gastritis",
        "colitis",
        "crohn",
        "nephropathy",
        "retinopathy",
        "kidney",
        "renal",
        "dermatitis",
        "psoriasis",
        "eczema",
        "tuberculosis",
        "sepsis",
        "hiv",
        "aids",
        "chemotherapy",
        "radiotherapy",
        "metformin",
        "lisinopril",
        "atorvastatin",
        "amlodipine",
        "omeprazole",
        "losartan",
        "albuterol",
        "gabapentin",
        "hydrochlorothiazide",
        "sertraline",
        "simvastatin",
        "levothyroxine",
        "azithromycin",
        "amoxicillin",
        "prednisone",
        "ibuprofen",
        "acetaminophen",
        "insulin",
        "warfarin",
        "apixaban",
        "clopidogrel",
        "furosemide",
        "metoprolol",
        "carvedilol",
        "fluoxetine",
        "escitalopram",
        "duloxetine",
        "alprazolam",
        "lorazepam",
        "oxycodone",
        "hydrocodone",
        "tramadol",
        "morphine",
        "fentanyl",
        "semaglutide",
        "ozempic",
        "eliquis",
        "xarelto",
        "lipitor",
        "zoloft",
        "prozac",
        "lexapro",
        "xanax",
        "adderall",
        "ritalin",
        "humira",
        "keytruda",
    }
)


def _has_extended_phi_trigger(text: str) -> bool:
    """Fast O(n) check for whether text contains any clinical PHI/PII trigger word."""
    return not _EXTENDED_PHI_TRIGGER_WORDS.isdisjoint(
        _ALPHA_WORD_RE.findall(text.lower())
    )


INLINE_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(?:api[_-]?key|secret(?:[_-]?key|[_-]?token)?|access[_-]?token|auth[_-]?token|bearer[_-]?token|password|passwd|token)\s*[:=]\s*(?:['\"][^'\"]+['\"]|[^\s,;'\"]+)"
)

_PII_CANDIDATE_RE = re.compile(
    r"@|\d(?:[().\-\s]*\d){8}|mrn|patient|subject|med[ _-]?rec|hcid|confidential medical report|diagnosis:",
    re.IGNORECASE,
)

_FILENAME_SSN_PATTERN = re.compile(
    _SECRET_BOUND_LEFT + r"\d{3}[-.\s]?\d{2}[-.\s]?\d{4}" + _SECRET_BOUND_RIGHT
)
_FILENAME_CREDIT_CARD_PATTERN = re.compile(
    _SECRET_BOUND_LEFT + r"(?:\d[ -]*?){13,16}" + _SECRET_BOUND_RIGHT
)
_FILENAME_PHONE_PATTERN = re.compile(
    _SECRET_BOUND_LEFT
    + r"(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}"
    + _SECRET_BOUND_RIGHT
)

PII_FILENAME_PATTERNS = [
    # SSN pattern
    _FILENAME_SSN_PATTERN,
    # Credit Card pattern
    _FILENAME_CREDIT_CARD_PATTERN,
    # Email pattern
    EMAIL_PATTERN,
    # Phone number pattern
    _FILENAME_PHONE_PATTERN,
    # Health ID / Patient ID / Medical Record patterns
    MEDICAL_ID_PATTERN,
    PATIENT_SUBJECT_ID_PATTERN,
    CLINICAL_PII_PATTERN,
    _FILENAME_CLINICAL_PII_PATTERN,
    _CLINICAL_DIAGNOSIS_TERM_PATTERN,
    _MEDICATION_DOSAGE_PATTERN,
    _CLINICAL_MEDICATION_TERM_PATTERN,
]
SUB_TOKEN_PATTERN = re.compile(r"([_\-/\\])")
_DB_DECRYPTION_KEY_ID_PATTERN = re.compile(
    r"^DatabaseDecryptionKey_(?:[0-9a-f]{32}|[0-9a-f]{64})$",
    re.IGNORECASE,
)
_DB_DECRYPTION_KEY_ID_SUB_PATTERN = re.compile(
    r"DatabaseDecryptionKey_(?:[0-9a-f]{32}|[0-9a-f]{64})(?![0-9a-zA-Z])",
    re.IGNORECASE,
)
_HEX_KEY_DIGEST_PATTERN = re.compile(
    r"^(?:[0-9a-f]{32}|[0-9a-f]{64})$",
    re.IGNORECASE,
)


def calculate_shannon_entropy(text: str) -> float:
    """Calculate Shannon entropy (in bits per symbol) of a string."""
    if not text:
        return 0.0
    length = len(text)
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    entropy = 0.0
    for count in counts.values():
        p = count / length
        entropy -= p * math.log2(p)
    return entropy


def _is_high_entropy_single_token(clean_token: str) -> bool:
    """Check if a single atomic token exhibits high Shannon entropy indicative of secret credentials."""
    if len(clean_token) < 20:
        return False
    has_digit = any(c.isdigit() for c in clean_token)
    has_lower = any(c.islower() for c in clean_token)
    has_upper = any(c.isupper() for c in clean_token)

    if (
        (has_digit and (has_lower or has_upper))
        or (has_lower and has_upper)
        or len(clean_token) >= 32
    ):
        entropy = calculate_shannon_entropy(clean_token)
        if entropy >= 3.8 and len(clean_token) >= 24:
            return True
        if entropy >= 4.2 and len(clean_token) >= 20:
            return True
    return False


def _is_high_entropy_token(token: str) -> bool:
    """Check if a word/token exhibits high Shannon entropy indicative of secret credentials."""
    if "<USER_HOME>" in token or "REDACTED" in token or "[STATUS:" in token:
        return False
    clean_token = token.strip(".,;:\"'()[]{}<>!@#$%^&*+=/\\")
    if len(clean_token) < 20:
        return False
    if _DB_DECRYPTION_KEY_ID_PATTERN.match(clean_token):
        return False
    if "DatabaseDecryptionKey_" in clean_token:
        clean_token = _DB_DECRYPTION_KEY_ID_SUB_PATTERN.sub("", clean_token).strip(
            ".,;:\"'()[]{}<>!@#$%^&*+=/\\_- "
        )
        if len(clean_token) < 20:
            return False

    segments = [s for s in re.split(r"[_\-/\\:]+", clean_token) if s]
    if len(segments) > 1:
        return any(_is_high_entropy_single_token(s) for s in segments)

    return _is_high_entropy_single_token(clean_token)


def redact_proxy_url(proxy_url: str) -> str:
    """Redact embedded userinfo credentials from a proxy URI while preserving scheme, host, and port."""
    if not isinstance(proxy_url, str) or not proxy_url:
        return ""

    stripped = proxy_url.strip()
    if not stripped:
        return ""
    if stripped == "<DECRYPTION_FAILED>":
        return stripped
    if stripped.startswith("enc:"):
        return "[REDACTED]"

    try:
        parsed = urlsplit(stripped)
    except ValueError:
        redacted = URL_USERINFO_PATTERN.sub(r"\1[REDACTED]@", stripped)
        if redacted != stripped:
            return redacted
        if "@" in stripped:
            _, _, hostport = stripped.rpartition("@")
            return f"[REDACTED]@{hostport}"
        return stripped

    if "@" in parsed.netloc:
        _, _, hostport = parsed.netloc.rpartition("@")
        return urlunsplit(
            (
                parsed.scheme,
                f"[REDACTED]@{hostport}",
                parsed.path,
                parsed.query,
                parsed.fragment,
            )
        )

    if "://" not in stripped and "@" in stripped:
        _, _, hostport = stripped.rpartition("@")
        return f"[REDACTED]@{hostport}"

    return stripped


def contains_secrets(text: str) -> bool:
    """Check if text contains API keys, JWT tokens, Bearer tokens, private keys, SSNs, credit cards, URL credentials, or high-entropy secrets."""
    if not isinstance(text, str) or not text:
        return False

    if ENC_CREDENTIAL_PATTERN.search(text):
        return True
    if KEY_VALUE_SECRET_PATTERN.search(text):
        return True
    if "://" in text and "@" in text and URL_USERINFO_PATTERN.search(text):
        return True
    for pat in SECRET_KEY_PATTERNS:
        if pat.search(text):
            return True
    if BEARER_TOKEN_PATTERN.search(text):
        return True
    if JWT_PATTERN.search(text):
        return True
    if PRIVATE_KEY_PATTERN.search(text):
        return True
    if SSN_PATTERN.search(text):
        return True

    for match in CREDIT_CARD_PATTERN.finditer(text):
        digits = "".join(c for c in match.group(0) if c.isdigit())
        if 13 <= len(digits) <= 16:
            return True

    words = text.split()
    for word in words:
        if len(word) >= 20 and _is_high_entropy_token(word):
            return True

    return False


_SECRET_CANDIDATE_RE = re.compile(
    r"enc:|=|:|-|eyJ|sk_|gh[pousr]_|A[KS]IA|key-|bearer|private key|\d(?:[ -]*\d){12}|[^\s]{20}",
    re.IGNORECASE,
)


def _redact_credit_cards(text: str, replacement: str) -> str:
    """Replace 13-to-16-digit credit card matches in ``text`` with ``replacement``."""

    def _card_replacer(match: re.Match) -> str:
        s = match.group(0)
        digits = "".join(c for c in s if c.isdigit())
        if 13 <= len(digits) <= 16:
            return replacement
        return s

    return CREDIT_CARD_PATTERN.sub(_card_replacer, text)


def _redact_secret_patterns(text: str, replacement: str = "") -> str:
    """Redact secret tokens and API credentials from string text."""
    if not isinstance(text, str) or not text:
        return text if text is not None else ""

    if _SECRET_CANDIDATE_RE.search(text) is None:
        return text

    result = text

    # Strip encrypted credential tokens and prefixes starting with 'enc:'
    if "enc:" in result:
        result = ENC_CREDENTIAL_PATTERN.sub(replacement, result)

    # Mask key-value secrets (e.g. password=super_secret -> password=[REDACTED])
    if "=" in result:
        if replacement:
            result = KEY_VALUE_SECRET_PATTERN.sub(rf"\1={replacement}", result)
        else:
            result = KEY_VALUE_SECRET_PATTERN.sub(r"\1=[REDACTED]", result)

    # Mask URL userinfo credentials (e.g. scheme://user:pass@proxy:8080 -> scheme://[REDACTED]@proxy:8080)
    if "://" in result and "@" in result:
        url_mask = replacement or "[REDACTED]"
        result = URL_USERINFO_PATTERN.sub(
            lambda m: f"{m.group(1)}{url_mask}@",
            result,
        )

    if "PRIVATE KEY" in result.upper():
        result = PRIVATE_KEY_PATTERN.sub(replacement, result)

    if "bearer" in result.lower():
        result = BEARER_TOKEN_PATTERN.sub(replacement, result)

    if "eyJ" in result:
        result = JWT_PATTERN.sub(replacement, result)

    if "sk_" in result:
        result = SECRET_KEY_PATTERNS[0].sub(replacement, result)
    if any(p in result for p in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")):
        result = SECRET_KEY_PATTERNS[1].sub(replacement, result)
    if "AKIA" in result or "ASIA" in result:
        result = SECRET_KEY_PATTERNS[2].sub(replacement, result)
    if ":" in result or "=" in result:
        result = SECRET_KEY_PATTERNS[3].sub(replacement, result)
    if "key-" in result.lower():
        result = SECRET_KEY_PATTERNS[4].sub(replacement, result)
    if "sk_" in result:
        result = SECRET_KEY_PATTERNS[5].sub(replacement, result)

    if "-" in result:
        result = SSN_PATTERN.sub(replacement, result)

    if any(c.isdigit() for c in result):
        result = _redact_credit_cards(result, replacement)

    words = result.split()
    new_words = []
    modified = False
    for word in words:
        if len(word) < 20:
            new_words.append(word)
            continue

        stripped_id = word.strip(".,;:\"'()[]{}<>")
        if _DB_DECRYPTION_KEY_ID_PATTERN.match(stripped_id):
            new_words.append(word)
            continue

        if any(sep in word for sep in ("_", "-", "/", "\\")):
            lead_len = len(word) - len(word.lstrip("\"'([<{"))
            lead_punct = word[:lead_len]
            rest = word[lead_len:]
            trail_len = len(rest) - len(rest.rstrip("\"')]>},;:"))
            trail_punct = rest[len(rest) - trail_len :] if trail_len else ""
            core_word = rest[: len(rest) - trail_len] if trail_len else rest

            sub_tokens = SUB_TOKEN_PATTERN.split(core_word)
            new_sub_tokens = []
            sub_modified = False
            has_kept_content = False
            for idx, st in enumerate(sub_tokens):
                is_db_key_digest = (
                    idx >= 2
                    and sub_tokens[idx - 1] == "_"
                    and sub_tokens[idx - 2].endswith("DatabaseDecryptionKey")
                    and bool(_HEX_KEY_DIGEST_PATTERN.match(st.strip(".,;:\"'()[]{}<>")))
                )
                is_db_key_prefix = (
                    st.endswith("DatabaseDecryptionKey")
                    and idx + 2 < len(sub_tokens)
                    and sub_tokens[idx + 1] == "_"
                    and bool(
                        _HEX_KEY_DIGEST_PATTERN.match(
                            sub_tokens[idx + 2].strip(".,;:\"'()[]{}<>")
                        )
                    )
                    and not _is_high_entropy_token(st[: -len("DatabaseDecryptionKey")])
                )
                is_redacted_placeholder = (
                    idx >= 2
                    and sub_tokens[idx - 1] == "_"
                    and sub_tokens[idx - 2].endswith("[REDACTED")
                    and st.startswith("SECRET]")
                )
                if (
                    st in ("_", "-", "/", "\\")
                    or not st
                    or is_db_key_digest
                    or is_db_key_prefix
                    or is_redacted_placeholder
                ):
                    new_sub_tokens.append(st)
                    if st not in ("_", "-", "/", "\\") and st:
                        has_kept_content = True
                elif len(st) >= 20 and _is_high_entropy_token(st):
                    if replacement:
                        new_sub_tokens.append(replacement)
                        has_kept_content = True
                    sub_modified = True
                else:
                    new_sub_tokens.append(st)
                    has_kept_content = True
            if sub_modified:
                if has_kept_content:
                    new_words.append(
                        f"{lead_punct}{''.join(new_sub_tokens)}{trail_punct}"
                    )
                modified = True
            else:
                new_words.append(word)
        elif _is_high_entropy_token(word):
            lead_len = len(word) - len(word.lstrip("\"'([<{"))
            lead_punct = word[:lead_len]
            rest = word[lead_len:]
            trail_len = len(rest) - len(rest.rstrip("\"')]>},;:"))
            trail_punct = rest[len(rest) - trail_len :] if trail_len else ""
            if replacement:
                new_words.append(f"{lead_punct}{replacement}{trail_punct}")
            modified = True
        else:
            new_words.append(word)

    if modified:
        result = " ".join(new_words)

    if not replacement:
        result = " ".join(result.split())

    return result


def sanitize_secret_patterns(text: str, replacement: str = "") -> str:
    """Scrub or replace secret tokens and API credentials from string text.

    Scrubs API keys (sk_live_, ghp_, AKIA), Bearer tokens, JWT strings,
    private keys, SSNs, credit card numbers, key=value secrets, enc: payloads,
    and high-entropy secret tokens.
    """
    return _redact_secret_patterns(text, replacement=replacement)


def scrub_pii_and_phi(
    text: str,
    *,
    replacement: str | None = None,
    clinical_placeholder: str = "[REDACTED_PHI]",
) -> str:
    """Scrub PII, clinical PHI, and secret credentials from text using shared patterns.

    When ``replacement`` is ``None`` (default), replaces each matched category with a
    typed placeholder (``[REDACTED_SSN]``, ``[REDACTED_CARD]``, ``[REDACTED_PHONE]``,
    ``[REDACTED_EMAIL]``, ``clinical_placeholder``, and ``[REDACTED_SECRET]``) while
    preserving surrounding whitespace and newlines.

    When ``replacement`` is provided (e.g. ``""`` for keyword/embedding extraction),
    replaces matched PII/PHI/secrets with ``replacement`` (collapsing whitespace when
    empty) so no placeholder tokens enter downstream tokenizers or embeddings.
    """
    if not isinstance(text, str) or not text:
        return text if text is not None else ""

    strip_mode = replacement is not None and replacement == ""
    pii_sub = " " if strip_mode else replacement
    result = text

    # Mask URL userinfo credentials before email scrubbing so user:pass@host.tld
    # does not get partially matched as an email address.
    if "://" in result and "@" in result:
        url_mask = (
            "[REDACTED_SECRET]"
            if replacement is None
            else (replacement or "[REDACTED]")
        )
        result = URL_USERINFO_PATTERN.sub(
            lambda m: f"{m.group(1)}{url_mask}@",
            result,
        )

    if _PII_CANDIDATE_RE.search(result) is not None:
        if "-" in result:
            result = SSN_PATTERN.sub(
                "[REDACTED_SSN]" if pii_sub is None else pii_sub, result
            )

        if any(c.isdigit() for c in result):
            result = _redact_credit_cards(
                result, "[REDACTED_CARD]" if pii_sub is None else pii_sub
            )
            result = PHONE_PATTERN.sub(
                "[REDACTED_PHONE]" if pii_sub is None else pii_sub, result
            )

        if "@" in result:
            result = EMAIL_PATTERN.sub(
                "[REDACTED_EMAIL]" if pii_sub is None else pii_sub, result
            )

        phi_mask = clinical_placeholder if pii_sub is None else pii_sub
        result = MEDICAL_ID_PATTERN.sub(phi_mask, result)
        result = PATIENT_SUBJECT_ID_PATTERN.sub(phi_mask, result)
        result = CLINICAL_PII_PATTERN.sub(phi_mask, result)

    if _has_extended_phi_trigger(result):
        ext_mask = clinical_placeholder if pii_sub is None else pii_sub
        result = _LABELED_PERSON_NAME_PATTERN.sub(ext_mask, result)
        result = _UNLABELED_CLINICAL_NAME_PATTERN.sub(ext_mask, result)
        result = _DOB_PATTERN.sub(ext_mask, result)
        result = _LABELED_DIAGNOSIS_CLAUSE_PATTERN.sub(ext_mask, result)
        result = _LABELED_MEDICATION_CLAUSE_PATTERN.sub(ext_mask, result)
        result = _MEDICATION_DOSAGE_PATTERN.sub(ext_mask, result)
        result = _CLINICAL_DIAGNOSIS_TERM_PATTERN.sub(ext_mask, result)
        result = _CLINICAL_MEDICATION_TERM_PATTERN.sub(ext_mask, result)

    if ":" in result or "=" in result:
        result = INLINE_SECRET_ASSIGNMENT_PATTERN.sub(
            "[REDACTED_SECRET]" if pii_sub is None else pii_sub, result
        )

    result = _redact_secret_patterns(
        result,
        replacement="[REDACTED_SECRET]" if replacement is None else replacement,
    )

    if strip_mode:
        result = " ".join(result.split())

    return result


def sanitize_text(text: str) -> str:
    """Sanitize extracted text synchronously during the extraction lifecycle.

    This function strips:
    - Florence-2/VLM location tokens (e.g., <loc_150>)
    - Numeric coordinate arrays in brackets (e.g., [100, 150, 200, 250])
    - General HTML/XML tags (e.g., <div>, <OD>)
    It then normalizes whitespaces and preserves standard status messages.
    """
    if not text:
        return text

    # Standard status strings (e.g., [STATUS:EMPTY], [STATUS:SKIPPED]) are returned as-is
    if text.startswith("[STATUS:") and text.endswith("]"):
        return text

    # Strip Florence-2 location tokens
    text = FLORENCE_LOC_PATTERN.sub("", text)

    # Strip numeric coordinate arrays
    text = COORD_ARRAY_PATTERN.sub("", text)

    # Strip generic HTML / XML tags and Florence-2 task tags
    text = HTML_XML_TAG_PATTERN.sub("", text)

    # Strip truncated trailing VLM/HTML tag at the very end of the text stream
    text_rstrip = text.rstrip()
    if TRUNCATED_TAG_PATTERN.search(text_rstrip):
        text = TRUNCATED_TAG_PATTERN.sub("", text_rstrip)

    # Redact API keys, JWTs, Bearer tokens, private keys, SSNs, credit cards, and high-entropy secrets
    text = sanitize_secret_patterns(text, replacement="[REDACTED_SECRET]")

    # Normalize horizontal whitespaces (spaces, tabs)
    text = HORIZONTAL_WHITESPACE_PATTERN.sub(" ", text)

    # Normalize multiple newlines to a single newline
    text = VERTICAL_WHITESPACE_PATTERN.sub("\n", text)

    return text.strip()
