"""Transfer synthetic export data from a workspace VM and inspect its review copy."""

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from e2e_tests.resources.sql_probe import COMPUTE_API, delete_after


SCRIPT = Path(__file__).with_suffix(".ps1")
PROBE_TIMEOUT_SECONDS = 15 * 60
# A tamper probe waits for its start time, writes for 2 minutes, then waits up to 10 minutes for the handover.
TAMPER_TIMEOUT_SECONDS = 25 * 60
TAMPER_ATTEMPTS = ("overwrite", "add", "delete")
MARKER = "AIRLOCK_PROBE_RESULT="
FAILED = "AIRLOCK_PROBE_FAILED="
# The stages that the PowerShell probe reports. The test shows no other text from the VM.
STAGES = (
    "parameters",
    "private-dns",
    "upload",
    "tamper",
    "review-file-missing",
    "review-file-link",
    "review-file-size",
    "review-file-hash",
    "review-list",
)
# A resource ID holds the subscription ID. A failure report needs the rest of the ID only.
SUBSCRIPTION = re.compile(r"/subscriptions/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", re.I)


def without_subscription(text):
    return SUBSCRIPTION.sub("/subscriptions/<redacted>", text)


def validate_parameters(*, vm_id, location, phase, probe_id, blob_name, content, container_url):
    """Reject path and command injection before creating a Run Command resource."""
    if not isinstance(vm_id, str) or not re.fullmatch(
        r"/subscriptions/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
        r"/resourceGroups/[a-zA-Z0-9_.()-]+"
        r"/providers/Microsoft\.Compute/virtualMachines/[a-zA-Z0-9-]+",
        vm_id,
        re.I,
    ):
        raise ValueError("Expected an Azure VM resource ID")
    if not isinstance(location, str) or not re.fullmatch(r"[a-z0-9]+", location):
        raise ValueError("Expected an Azure region name")
    if phase not in ("upload", "read", "tamper"):
        raise ValueError("Expected an upload, read or tamper probe phase")
    if not isinstance(probe_id, str) or not re.fullmatch(r"[a-f0-9]{32}", probe_id):
        raise ValueError("Expected a 32-character probe ID")
    if not isinstance(blob_name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", blob_name):
        raise ValueError("Expected a safe, flat blob name")
    if blob_name.endswith(".") or blob_name.split(".", 1)[0].upper() in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"{kind}{n}" for kind in ("COM", "LPT") for n in range(1, 10)),
    }:
        raise ValueError("Expected a valid Windows file name")
    if not isinstance(content, str):
        raise ValueError("Expected synthetic text content")
    encoded = content.encode("utf-8")
    if not 0 < len(encoded) <= 16384:
        raise ValueError("Expected 1 to 16384 bytes of synthetic text")
    if phase == "read":
        if container_url is not None:
            raise ValueError("A read probe must not receive a container URL")
    else:
        # Do not put the rejected URL in an exception: it contains a SAS token.
        try:
            parsed = urlsplit(container_url) if isinstance(container_url, str) else None
            valid = (
                parsed is not None
                and parsed.scheme == "https"
                and re.fullmatch(r"[a-z0-9]{3,24}\.blob\.core\.windows\.net", parsed.netloc)
                and re.fullmatch(r"/[a-z0-9](?:[a-z0-9-]{1,61})[a-z0-9]", parsed.path)
                and "--" not in parsed.path
                and parsed.fragment == ""
                and len(parse_qs(parsed.query).get("sig", [])) == 1
                and not any(char.isspace() for char in container_url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Expected an AzureCloud blob container SAS URL")
    return encoded


def _unique_object(items):
    if len({key for key, _ in items}) != len(items):
        raise ValueError("Duplicate evidence keys")
    return dict(items)


def tamper_evidence(evidence, probe_id, expected_hash):
    """A tamper probe reports its write attempts, the writes that got an HTTP answer, the writes that got an accept
    or a refusal, the writes that Azure accepted, its start delay, and the HTTP status and the storage error code of
    each final attempt."""
    final = evidence.get("final")
    counts = ("accepted_writes", "definitive_writes", "answered_writes", "attempted_writes")
    if (
        set(evidence) != {"phase", "probe", "sha256", *counts, "start_delay_seconds", "final"}
        or (evidence["phase"], evidence["probe"], evidence["sha256"]) != ("tamper", probe_id, expected_hash)
        or any(type(evidence[key]) is not int or evidence[key] < 0 for key in (*counts, "start_delay_seconds"))
        or not evidence["accepted_writes"]
        <= evidence["definitive_writes"]
        <= evidence["answered_writes"]
        <= evidence["attempted_writes"]
        or not isinstance(final, dict)
        or set(final) != set(TAMPER_ATTEMPTS)
        or any(
            not isinstance(answer, dict)
            or set(answer) != {"status", "code"}
            or type(answer["status"]) is not int
            # The case logs the error code, so it must be a name only.
            or type(answer["code"]) is not str
            or not re.fullmatch(r"[A-Za-z0-9]{0,64}", answer["code"])
            for answer in final.values()
        )
    ):
        raise AssertionError("Airlock tamper probe returned invalid evidence")
    return evidence


def probe_result(*, resource, phase, probe_id, expected_hash):
    """Accept only the exact successful evidence emitted by this probe."""
    # The resource is keyword-only. pytest shows only the positional arguments of a frame in a failure report.
    properties = resource.get("properties", {})
    view = properties.get("instanceView", {})
    state = view.get("executionState", "")
    output = view.get("output", "")
    failed = properties.get("provisioningState") in ("Failed", "Canceled") or state in (
        "Failed",
        "Canceled",
        "TimedOut",
    )
    if failed or (state == "Succeeded" and (type(view.get("exitCode")) is not int or view["exitCode"] != 0)):
        lines = output.splitlines() if isinstance(output, str) else []
        stages = [line[len(FAILED) :].strip() for line in lines if line.startswith(FAILED)]
        stage = ",".join(name for name in stages if name in STAGES) or "unknown"
        raise AssertionError(f"Airlock probe failed: state={state}, exitCode={view.get('exitCode')}, stage={stage}")
    if state != "Succeeded":
        return False
    if view.get("error"):
        raise AssertionError("Airlock probe did not exit successfully")
    lines = output.strip().splitlines() if isinstance(output, str) else []
    if len(lines) != 1 or not lines[0].startswith(MARKER):
        raise AssertionError("Airlock probe did not return exactly one result")
    try:
        evidence = json.loads(lines[0][len(MARKER) :], object_pairs_hook=_unique_object)
    except (ValueError, TypeError):
        raise AssertionError("Airlock probe returned invalid evidence") from None
    if phase == "tamper":
        return tamper_evidence(evidence, probe_id, expected_hash)
    expected = {"phase": phase, "probe": probe_id, "sha256": expected_hash}
    if evidence != expected:
        raise AssertionError("Airlock probe data did not match the expected content")
    return True


async def run_probe(arm, *, vm_id, location, phase, probe_id, blob_name, content, container_url=None, start_at=None):
    # The VM ID is keyword-only. pytest shows only the positional arguments of a frame in a failure report.
    encoded = validate_parameters(
        vm_id=vm_id,
        location=location,
        phase=phase,
        probe_id=probe_id,
        blob_name=blob_name,
        content=content,
        container_url=container_url,
    )
    expected_hash = hashlib.sha256(encoded).hexdigest()
    parameters = {
        "Phase": phase,
        "ProbeId": probe_id,
        "BlobName": blob_name,
        "ContentBase64": base64.b64encode(encoded).decode("ascii"),
        "ExpectedSha256": expected_hash,
    }
    if (phase == "tamper") != isinstance(start_at, datetime):
        raise ValueError("Only a tamper probe has a start time")
    if phase == "tamper":
        parameters["StartAt"] = start_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    timeout = TAMPER_TIMEOUT_SECONDS if phase == "tamper" else PROBE_TIMEOUT_SECONDS
    properties = {
        "source": {"script": SCRIPT.read_text()},
        "parameters": [{"name": name, "value": value} for name, value in parameters.items()],
        "timeoutInSeconds": timeout - 5 * 60,
        "treatFailureAsDeploymentFailure": True,
    }
    if container_url is not None:
        properties["protectedParameters"] = [{"name": "ContainerUrl", "value": container_url}]
    command = f"{vm_id}/runCommands/airlock-probe-{uuid4().hex}"
    try:
        # An accepted PUT can lose its response. Register cleanup before sending it.
        async with delete_after(arm, command, COMPUTE_API):
            async with asyncio.timeout(timeout):
                await arm.request("PUT", command, COMPUTE_API, body={"location": location, "properties": properties})
                while True:
                    resource = await arm.request("GET", command, COMPUTE_API, expand=True)
                    result = probe_result(
                        resource=resource, phase=phase, probe_id=probe_id, expected_hash=expected_hash
                    )
                    if result:
                        return result if phase == "tamper" else None
                    await asyncio.sleep(10)
    except BaseException as error:
        # A note of delete_after names the Run Command with its full resource ID.
        if getattr(error, "__notes__", None):
            error.__notes__ = [without_subscription(note) for note in error.__notes__]
        raise
