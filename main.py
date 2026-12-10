import json
from datetime import date, datetime
import os
import re
import uuid
from typing import Any, Dict
from urllib.parse import urlencode, urlparse

import httpx

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agent import root_agent

from privacy.gateway import PrivacyGateway

from referral import (
    create_referral,
    get_referral,
    list_referrals,
)

from research_dashboard import (
    router as research_router,
)

from referral_launch import (
    router as referral_launch_router,
)


# ============================================================
# TRIAL METADATA LOOKUP (safe when local trial files are absent)
# ============================================================

def _walk_dicts(value):
    """Yield dictionaries recursively from JSON-like trial records."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _find_trial_metadata(trial_id: str) -> Dict[str, str]:
    """Find a matching local trial JSON and extract PI/affiliation if present."""
    wanted = (trial_id or "").strip().lower()
    result = {"title": "", "pi": "", "affiliation": "", "sponsor": ""}
    if not wanted:
        return result

    roots = [os.path.join(os.path.dirname(__file__), "Trial_List"), "Trial_List"]
    seen_paths = set()
    for root in roots:
        root = os.path.abspath(root)
        if root in seen_paths or not os.path.isdir(root):
            continue
        seen_paths.add(root)
        for dirpath, _, filenames in os.walk(root):
            for filename in filenames:
                if not filename.lower().endswith(".json"):
                    continue
                path = os.path.join(dirpath, filename)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                for obj in _walk_dicts(payload):
                    ids = [obj.get(k) for k in ("trial_id", "nct_id", "NCTId", "id")]
                    ids += [obj.get("protocolSection", {}).get("identificationModule", {}).get("nctId")]
                    if not any(str(v or "").strip().lower() == wanted for v in ids):
                        continue
                    # Prefer explicit project fields, then ClinicalTrials.gov structures.
                    result["title"] = str(obj.get("title") or obj.get("briefTitle") or obj.get("protocolSection", {}).get("identificationModule", {}).get("briefTitle") or "").strip()
                    result["pi"] = str(obj.get("pi_name") or obj.get("principal_investigator") or obj.get("principalInvestigator") or "").strip()
                    result["affiliation"] = str(obj.get("institution") or obj.get("affiliation") or obj.get("pi_affiliation") or "").strip()
                    result["sponsor"] = str(obj.get("sponsor") or "").strip()
                    officials = obj.get("protocolSection", {}).get("contactsLocationsModule", {}).get("overallOfficials", [])
                    if not officials:
                        officials = obj.get("overallOfficials", [])
                    if not result["pi"] and isinstance(officials, list):
                        for official in officials:
                            if not isinstance(official, dict):
                                continue
                            role = str(official.get("role", "")).lower().replace("_", " ")
                            if "principal investigator" in role or role.strip() == "pi":
                                result["pi"] = str(official.get("name") or "").strip()
                                result["affiliation"] = result["affiliation"] or str(official.get("affiliation") or "").strip()
                                if result["pi"]:
                                    break
                    if result["pi"] or result["title"] or result["affiliation"]:
                        return result
    return result


def _trial_card_metadata(trial_id: str) -> Dict[str, str]:
    """Stable card-enrichment wrapper; never raises for missing trial metadata."""
    try:
        return _find_trial_metadata(trial_id)
    except Exception as exc:
        print(f"Trial metadata lookup skipped: {type(exc).__name__}: {exc}")
        return {"title": "", "pi": "", "affiliation": "", "sponsor": ""}


# ============================================================
# FASTAPI APPLICATION
# ============================================================

app = FastAPI(
    title="HeLaSync API",
    description=(
        "HeLaSync clinical trial matching, "
        "CDS Hooks, and clinical research referral API"
    ),
    version="1.6.4",
)


# ============================================================
# CORS
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# PRIVACY GATEWAY
# ============================================================

privacy_gateway = PrivacyGateway()


# ============================================================
# GOOGLE ADK
# ============================================================

APP_NAME = "helasync"

session_service = InMemorySessionService()

runner = Runner(
    agent=root_agent,
    app_name=APP_NAME,
    session_service=session_service,
)


# ============================================================
# RESEARCH REFERRAL DASHBOARD
# ============================================================

app.include_router(research_router)


# ============================================================
# STAGE 2D REFERRAL LAUNCH WORKFLOW
# ============================================================

app.include_router(referral_launch_router)



# ============================================================
# FHIR / PRIVACY NORMALIZATION HELPERS
# ============================================================

def _resource_from_entry(entry: Any) -> Dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    resource = entry.get("resource")
    if isinstance(resource, dict):
        return resource
    if entry.get("resourceType"):
        return entry
    return None


def flatten_prefetch(prefetch: Dict[str, Any]) -> list[Dict[str, Any]]:
    resources: list[Dict[str, Any]] = []

    for value in (prefetch or {}).values():
        if value is None:
            continue

        if (
            isinstance(value, dict)
            and value.get("resourceType") == "Bundle"
        ):
            for entry in value.get("entry", []):
                resource = _resource_from_entry(entry)
                if resource:
                    resources.append(resource)
        elif isinstance(value, dict):
            resources.append(value)

    return resources


async def fetch_fhir_bundle(
    fhir_server: str,
    patient_id: str,
) -> Dict[str, Any]:
    """Fetch a Patient and related clinical resources from a FHIR R4 server.

    CDS Hooks prefetch is preferred when supplied. This fallback is used
    for Swagger/manual requests that omit prefetch. Only HTTPS FHIR servers
    are accepted here; production deployments should additionally enforce
    an administrator-configured host allowlist.
    """
    parsed = urlparse((fhir_server or "").strip())
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("fhirServer must be a valid HTTPS FHIR base URL")

    base = fhir_server.rstrip("/")
    entries: list[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add_resource(resource: Any) -> None:
        if not isinstance(resource, dict) or not resource.get("resourceType"):
            return
        key = (str(resource.get("resourceType")), str(resource.get("id", "")))
        if key in seen:
            return
        seen.add(key)
        entries.append({"resource": resource})

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        # Read the Patient directly. HAPI and standard FHIR servers expose
        # this as GET /Patient/{logical-id}.
        try:
            response = await client.get(f"{base}/Patient/{patient_id}", headers={"Accept": "application/fhir+json"})
            if response.status_code == 200:
                payload = response.json()
                if payload.get("resourceType") == "Patient":
                    add_resource(payload)
            else:
                print(f"FHIR Patient read returned HTTP {response.status_code}.")
        except Exception as exc:
            print(f"FHIR Patient read failed: {type(exc).__name__}: {exc}")

        # Fetch related resource types using the FHIR patient search parameter.
        resource_types = (
            "Condition",
            "Observation",
            "MedicationRequest",
            "MedicationStatement",
            "Procedure",
            "AllergyIntolerance",
        )
        for resource_type in resource_types:
            try:
                response = await client.get(
                    f"{base}/{resource_type}",
                    params={"patient": f"Patient/{patient_id}", "_count": "100"},
                    headers={"Accept": "application/fhir+json"},
                )
                if response.status_code != 200:
                    print(f"FHIR {resource_type} search returned HTTP {response.status_code}.")
                    continue
                payload = response.json()
                if payload.get("resourceType") == "Bundle":
                    for entry in payload.get("entry", []):
                        add_resource(_resource_from_entry(entry))
                elif payload.get("resourceType") == resource_type:
                    add_resource(payload)
            except Exception as exc:
                print(f"FHIR {resource_type} search failed: {type(exc).__name__}: {exc}")

    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": entries,
    }


def find_patient_resource(
    fhir_bundle: Dict[str, Any],
    patient_id: str,
) -> Dict[str, Any]:
    resources = []

    for entry in fhir_bundle.get("entry", []):
        resource = _resource_from_entry(entry)
        if resource:
            resources.append(resource)

    # First preference: explicit Patient resource with matching ID.
    for resource in resources:
        if (
            resource.get("resourceType") == "Patient"
            and str(resource.get("id", "")) == str(patient_id)
        ):
            return dict(resource)

    # Second preference: any Patient resource.
    for resource in resources:
        if resource.get("resourceType") == "Patient":
            patient = dict(resource)
            if not patient.get("id") and patient_id:
                patient["id"] = patient_id
            return patient

    # Last-resort synthetic Patient shell. The Privacy Gateway still
    # receives a valid Patient resource with the CDS patient ID.
    return {
        "resourceType": "Patient",
        "id": patient_id,
    }


def calculate_patient_age(birth_date: Any, today: date | None = None) -> int | None:
    """Calculate age in completed years from a FHIR date/dateTime birthDate."""
    if not birth_date:
        return None
    try:
        # FHIR Patient.birthDate is normally YYYY-MM-DD; tolerate ISO datetime.
        parsed = date.fromisoformat(str(birth_date)[:10])
        today = today or date.today()
        age = today.year - parsed.year - ((today.month, today.day) < (parsed.month, parsed.day))
        return age if age >= 0 else None
    except (TypeError, ValueError):
        return None


def normalize_patient(
    fhir_bundle: Dict[str, Any],
    patient_id: str,
    prefetch: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    patient = find_patient_resource(
        fhir_bundle,
        patient_id,
    )

    patient["resourceType"] = "Patient"

    # The CDS Hooks context patientId is authoritative for the
    # resource identity when a Patient resource is supplied.
    if patient_id:
        patient["id"] = patient_id

    return patient


def build_privacy_input(
    patient_id: str,
    patient: Dict[str, Any],
    fhir_bundle: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Build the exact shape expected by the Privacy Gateway.

    The critical fix is that `patient` is the actual FHIR Patient
    resource containing `resourceType=Patient` and `id=<patient_id>`.
    """

    resources = [
        _resource_from_entry(entry)
        for entry in fhir_bundle.get("entry", [])
    ]
    resources = [r for r in resources if r]

    conditions = [
        r for r in resources
        if r.get("resourceType") == "Condition"
    ]

    observations = [
        r for r in resources
        if r.get("resourceType") == "Observation"
    ]

    medications = [
        r for r in resources
        if r.get("resourceType") in {
            "MedicationRequest",
            "MedicationStatement",
        }
    ]

    procedures = [
        r for r in resources
        if r.get("resourceType") == "Procedure"
    ]

    allergies = [
        r for r in resources
        if r.get("resourceType") == "AllergyIntolerance"
    ]

    return {
        "patientId": patient_id,
        "patient": patient,
        "conditions": conditions,
        "observations": observations,
        "medications": medications,
        "procedures": procedures,
        "allergies": allergies,
    }

# ============================================================
# BASIC HEALTH CHECK
# ============================================================

@app.get("/")
async def root():

    return {
        "message": "HeLaSync API is running",
        "status": "healthy",
        "pipeline": "5-agent clinical trial matching pipeline",
        "version": "1.6.4",
    }


# ============================================================
# AGENT STATUS
# ============================================================

@app.get("/agent-status")
async def agent_status():

    return {
        "status": "healthy",
        "pipeline": [
            "Patient_Data_Agent",
            "Clinical_Profile_Agent",
            "Trial_Matching_Agent",
            "Eligibility_Verification_Agent",
            "CDS_Card_Agent",
        ],
    }


# ============================================================
# PRIVACY GATEWAY ENDPOINT
# ============================================================

@app.post("/privacy/process-patient")
async def process_patient(
    patient_data: Dict[str, Any]
):

    """
    Process patient information through the
    HeLaSync Privacy Gateway.

    The Privacy Gateway removes or transforms
    identifying patient information before data
    is passed to the HeLaSync AI pipeline.
    """

    try:

        # Accept either the new Privacy Gateway input shape or
        # the older CDS-style {patientId, fhirBundle} wrapper.
        if (
            isinstance(patient_data, dict)
            and "fhirBundle" in patient_data
            and "patient" not in patient_data
        ):
            direct_patient_id = patient_data.get(
                "patientId",
                "unknown-patient",
            )
            direct_bundle = patient_data.get(
                "fhirBundle",
                {
                    "resourceType": "Bundle",
                    "type": "collection",
                    "entry": [],
                },
            )
            direct_patient = normalize_patient(
                direct_bundle,
                direct_patient_id,
            )
            patient_data = build_privacy_input(
                direct_patient_id,
                direct_patient,
                direct_bundle,
            )

        sanitized_data = (
            privacy_gateway.process_patient(
                patient_data
            )
        )

        return {
            "status": "success",
            "privacy_processed": True,
            "data": sanitized_data,
        }

    except Exception as e:

        return {
            "status": "error",
            "privacy_processed": False,
            "error": str(e),
        }


# ============================================================
# CDS HOOKS SERVICE DISCOVERY
# ============================================================

@app.get("/cds-services")
async def cds_services():

    """
    CDS Hooks service discovery endpoint.
    """

    return {

        "services": [

            {
                "hook": "patient-view",

                "title": (
                    "HeLaSync Clinical Trial Matching"
                ),

                "description": (
                    "Identifies potentially relevant "
                    "clinical trials from the patient's "
                    "available clinical information."
                ),

                "id": "helasync",

                "prefetch": {

                    "patient":
                        "Patient/{{context.patientId}}",

                    "conditions":
                        "Condition?patient={{context.patientId}}",

                    "observations":
                        "Observation?patient={{context.patientId}}",

                    "medications":
                        "MedicationRequest?"
                        "patient={{context.patientId}}",
                },
            }

        ]

    }


# ============================================================
# HELASYNC CDS HOOK
# ============================================================

@app.post("/cds-services/helasync")
async def helasync_cds(
    request: Dict[str, Any]
):
    """
    Main HeLaSync CDS Hooks endpoint.

    CDS Hooks request -> FHIR normalization -> Privacy Gateway
    -> 5-agent pipeline -> clinician-facing CDS card.
    """

    try:
        hook_instance = request.get(
            "hookInstance",
            "helasync-hook-instance",
        )

        context = request.get("context", {}) or {}
        prefetch = request.get("prefetch", {}) or {}

        user_id = context.get(
            "userId",
            request.get("userId", "helasync-clinician"),
        )

        patient_id = context.get(
            "patientId",
            "unknown-patient",
        )

        print("")
        print("=" * 80)
        print("HELASYNC CDS REQUEST")
        print("=" * 80)
        print(f"Patient ID: {patient_id}")
        print(f"User ID: {user_id}")
        print(f"Hook instance: {hook_instance}")
        print(f"Prefetch keys: {list(prefetch.keys())}")

        # --------------------------------------------------------
        # 1. Build a FHIR Bundle from CDS Hooks prefetch. If prefetch
        # is absent (common in Swagger tests), retrieve resources from
        # the request's fhirServer using the patient ID.
        # --------------------------------------------------------
        resources = flatten_prefetch(prefetch)
        entries = [{"resource": r} for r in resources]
        has_clinical_resources = any(
            r.get("resourceType") not in {"Patient", "Bundle"}
            for r in resources
        )

        fhir_server = request.get("fhirServer") or request.get("fhir_server")
        if not has_clinical_resources and fhir_server and patient_id:
            print("Prefetch has no clinical resources; attempting FHIR server retrieval.")
            try:
                fetched_bundle = await fetch_fhir_bundle(
                    str(fhir_server),
                    str(patient_id),
                )
                entries = fetched_bundle.get("entry", [])
                print(f"FHIR retrieval returned {len(entries)} resources.")
            except Exception as fetch_error:
                print(f"FHIR fallback retrieval failed: {type(fetch_error).__name__}: {fetch_error}")

        fhir_bundle = {
            "resourceType": "Bundle",
            "type": "collection",
            "entry": entries,
        }

        print(f"FHIR Bundle contains {len(entries)} resources.")

        # --------------------------------------------------------
        # 2. Normalize Patient before Privacy Gateway.
        # --------------------------------------------------------
        patient = normalize_patient(
            fhir_bundle,
            patient_id,
            prefetch=prefetch,
        )

        print("")
        print("Normalized Patient resource:")
        print(json.dumps(patient, indent=2, default=str))

        # --------------------------------------------------------
        # 3. Prepare Privacy Gateway input.
        # IMPORTANT: the gateway receives a real FHIR Patient
        # resource under 'patient', not the old wrapper containing
        # only patientId/fhirBundle.
        # --------------------------------------------------------
        gateway_input = build_privacy_input(
            patient_id,
            patient,
            fhir_bundle,
        )

        print("")
        print("Privacy Gateway input prepared.")
        print(f"Explicit Patient ID passed to gateway: {patient_id}")

        # --------------------------------------------------------
        # 4. Privacy Gateway — fail closed.
        # --------------------------------------------------------
        try:
            sanitized_patient_data = privacy_gateway.process_patient(
                gateway_input
            )
        except Exception as privacy_error:
            import traceback

            print("")
            print("=" * 80)
            print("PRIVACY GATEWAY ERROR")
            print("=" * 80)
            print(f"Type: {type(privacy_error).__name__}")
            print(f"Message: {privacy_error}")
            traceback.print_exc()
            print("=" * 80)

            return {
                "cards": [
                    {
                        "summary": "HeLaSync Service Error",
                        "indicator": "warning",
                        "detail": (
                            "The HeLaSync Privacy Gateway could not "
                            "process the patient data."
                        ),
                        "source": {"label": "HeLaSync"},
                    }
                ]
            }

        print("Privacy Gateway processing succeeded.")
        if isinstance(sanitized_patient_data, dict):
            print(
                "Sanitized patient data keys: "
                f"{list(sanitized_patient_data.keys())}"
            )

        # --------------------------------------------------------
        # 5. Send only sanitized data to the agent pipeline.
        # --------------------------------------------------------
        patient_context = json.dumps(
            sanitized_patient_data,
            indent=2,
            default=str,
        )

        prompt = f"""
You are processing a CDS Hooks patient-view request for HeLaSync.

The following patient information has already passed through the
HeLaSync Privacy Gateway. Use ONLY this sanitized information for
clinical trial matching.

Do not expose direct patient identifiers in the CDS card.
Do not invent missing clinical information.

Sanitized patient context:
{patient_context}

Original CDS Hooks context:
{json.dumps(context, indent=2, default=str)}

Run the HeLaSync 5-agent pipeline and return ONLY valid JSON for
the final CDS Hooks response.
"""

        # --------------------------------------------------------
        # 6. ADK session.
        # --------------------------------------------------------
        # hookInstance is a request correlation identifier and may be reused
        # by Swagger/client retries; ADK session IDs must be unique.
        adk_session_id = f"cds-{uuid.uuid4().hex}"
        session = await session_service.create_session(
            app_name=APP_NAME,
            user_id=user_id,
            session_id=adk_session_id,
        )

        content = types.Content(
            role="user",
            parts=[types.Part(text=prompt)],
        )

        # --------------------------------------------------------
        # 7. Run pipeline.
        # --------------------------------------------------------
        print("")
        print("=" * 80)
        print("STARTING HELASYNC 5-AGENT PIPELINE")
        print("=" * 80)

        final_output = None

        async for event in runner.run_async(
            user_id=user_id,
            session_id=session.id,
            new_message=content,
        ):
            if event.is_final_response():
                if event.content and event.content.parts:
                    final_output = "".join(
                        part.text
                        for part in event.content.parts
                        if getattr(part, "text", None)
                    )

        # --------------------------------------------------------
        # 8. Parse final Agent 5 JSON.
        # --------------------------------------------------------
        if not final_output:
            result = {"cards": []}
        else:
            cleaned_output = (
                final_output
                .replace("```json", "")
                .replace("```", "")
                .strip()
            )

            try:
                result = json.loads(cleaned_output)
            except json.JSONDecodeError:
                print("Agent 5 returned invalid JSON:")
                print(final_output)
                result = {"cards": []}

        cards = result.get("cards", [])
        if not isinstance(cards, list):
            cards = []

        print("")
        print("=" * 80)
        print("FINAL CDS CARDS FROM AGENT 5")
        print("=" * 80)
        print(json.dumps(cards, indent=2, default=str))

        # --------------------------------------------------------
        # 9. Normalize each returned card to the locked HeLaSync
        # clinician-facing design and attach the Smart App link.
        # --------------------------------------------------------
        normalized_cards = []

        for card in cards:
            if not isinstance(card, dict):
                continue

            # Only opportunity cards should reach the EHR.
            summary = card.get(
                "summary",
                "Potential Clinical Trial Opportunity",
            )

            if summary != "Potential Clinical Trial Opportunity":
                continue

            detail = str(card.get("detail", ""))
            extension = card.get("extension", {}) or {}

            # Clean legacy/agent-generated title prefixes without inventing
            # trial metadata. If PI is unknown, omit the empty/"Not listed"
            # line rather than presenting it as part of the study synopsis.
            detail_lines = [line.strip() for line in detail.splitlines()]
            cleaned_lines = []
            for line in detail_lines:
                if line.lower().startswith("helasync:"):
                    line = line.split(":", 1)[1].strip()
                line = line.replace("HeLaSync HeLaSync ", "HeLaSync ")
                if line.lower().startswith("pi:") and line.split(":", 1)[1].strip().lower() in {
                    "", "not listed", "unknown", "n/a", "none"
                }:
                    continue
                if line:
                    cleaned_lines.append(line)
            detail = "\n".join(cleaned_lines)
            card["detail"] = detail

            trial_id = extension.get("helasync_trial_id")

            if not trial_id:
                # Backward-compatible fallback for older Agent 5 output.
                if "(" in detail and ")" in detail:
                    possible = (
                        detail.split("(")[-1]
                        .split(")")[0]
                        .strip()
                    )
                    if possible.upper().startswith("NCT"):
                        trial_id = possible

            # Deterministically enrich the card from the matching local
            # trial record; do not rely on the language model to invent PI.
            trial_meta = _trial_card_metadata(str(trial_id or ""))
            pi_name = trial_meta.get("pi", "").strip()

            # Render a compact, consistent synopsis: study title and PI only.
            # Deliberately omit institution/location from the clinician card.
            study_title = str(trial_meta.get("title", "") or "").strip()
            if not study_title:
                # Derive title from the agent detail if local metadata has no title.
                candidate_lines = [
                    line.strip() for line in detail.splitlines()
                    if line.strip()
                    and not re.match(r"^\s*(PI|Principal Investigator)\s*:", line, re.I)
                ]
                study_title = candidate_lines[0] if candidate_lines else ""

            study_title = re.sub(r"^\s*Clinical\s+Trial\s*:\s*", "", study_title, flags=re.I)
            study_title = re.sub(r"^\s*HeLaSync\s*:?\s*", "", study_title, flags=re.I)
            study_title = re.sub(r"^(?:HeLaSync\s+)+", "", study_title, flags=re.I).strip()
            # Remove a legacy appended trial identifier if present.
            study_title = re.sub(r"\s*\((?:NCT|NCTFAKE)[^)]+\)\s*$", "", study_title, flags=re.I).strip()

            detail_parts = []
            if study_title:
                detail_parts.append(f"Clinical Trial: {study_title}")

            # Add age to the clinician-facing CDS card from the FHIR Patient.
            patient_age = calculate_patient_age(patient.get("birthDate"))
            if patient_age is not None:
                detail_parts.append(f"Patient Age: {patient_age} years")

            if pi_name:
                detail_parts.append(f"PI: {pi_name}")
            card["detail"] = "\n\n".join(detail_parts)

            # Do not expose internal extension metadata to the EHR.
            card.pop("extension", None)

            # Locked CDS card wording.
            card["summary"] = "Potential Clinical Trial Opportunity"
            card["source"] = {"label": "HeLaSync"}
            card["indicator"] = "info"

            if trial_id:
                referral_url = (
                    "https://helasync.onrender.com/referral-launch?"
                    + urlencode(
                        {
                            "trial_id": trial_id,
                            "patient_id": patient_id,
                            "clinician_id": user_id,
                            "encounter_id": hook_instance,
                            "hook_instance": hook_instance,
                        }
                    )
                )

                # Smart App launch link.
                card["links"] = [
                    {
                        "label": "View Trial Details",
                        "url": referral_url,
                        "type": "absolute",
                    }
                ]

            else:
                card["links"] = []

            # CDS Hooks suggestions are rendered as action buttons by
            # CDS clients such as the Sandbox. Dismiss is intentionally
            # a suggestion rather than a link so it can appear as a
            # button and does not launch the Smart App.
            card["selectionBehavior"] = "at-most-one"
            card["suggestions"] = [
                {
                    "label": "Dismiss"
                }
            ]

            normalized_cards.append(card)

        print("")
        print("=" * 80)
        print("FINAL CDS RESPONSE")
        print("=" * 80)
        print(
            json.dumps(
                {"cards": normalized_cards},
                indent=2,
                default=str,
            )
        )
        print("=" * 80)

        return {"cards": normalized_cards}

    except Exception as e:
        import traceback

        print("")
        print("=" * 80)
        print("HELASYNC CDS PIPELINE ERROR")
        print("=" * 80)
        print(f"Type: {type(e).__name__}")
        print(f"Message: {e}")
        traceback.print_exc()
        print("=" * 80)

        return {
            "cards": [
                {
                    "summary": "HeLaSync Service Error",
                    "indicator": "warning",
                    "detail": (
                        "The HeLaSync clinical trial matching service "
                        "encountered an error while processing this request."
                    ),
                    "source": {"label": "HeLaSync"},
                }
            ]
        }


# ============================================================
# STAGE 2A / 2C
# REFERRAL API
# ============================================================

@app.post("/referrals")
async def create_referral_endpoint(
    payload: Dict[str, Any]
):

    """
    Create a HeLaSync clinical trial referral.

    This endpoint is retained for direct API testing
    and research workflow testing.
    """

    trial_id = payload.get(
        "trial_id"
    )

    patient_id = payload.get(
        "patient_id"
    )

    clinician_id = payload.get(
        "clinician_id"
    )

    encounter_id = payload.get(
        "encounter_id"
    )


    if not trial_id:

        return {

            "status": "error",

            "message":
                "trial_id is required",

        }


    if not patient_id:

        return {

            "status": "error",

            "message":
                "patient_id is required",

        }


    try:

        referral = create_referral(

            trial_id=trial_id,

            patient_id=patient_id,

            clinician_id=clinician_id,

            encounter_id=encounter_id,

            source=payload.get(
                "source",
                "CDS Hooks",
            ),

            patient_data=payload.get(
                "patient_data",
                {},
            ),

        )


        return referral


    except ValueError as e:

        return {

            "status": "error",

            "message":
                str(e),

        }


# ============================================================
# GET SINGLE REFERRAL
# ============================================================

@app.get(
    "/referrals/{referral_id}"
)
async def get_referral_endpoint(
    referral_id: str
):

    referral = get_referral(
        referral_id
    )


    if referral is None:

        return {

            "status": "error",

            "message":
                "Referral not found",

        }


    return referral


# ============================================================
# LIST REFERRALS
# ============================================================

@app.get("/referrals")
async def list_referrals_endpoint():

    return list_referrals()
