"""Check export probe evidence, token handling and bounded command cleanup."""

import asyncio
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from e2e_tests.resources import airlock_probe as probe


VM_ID = (
    "/subscriptions/00000000-0000-4000-8000-000000000000/resourceGroups/rg-tre-test-ws-1234"
    "/providers/Microsoft.Compute/virtualMachines/windowsvm1234"
)
PROBE_ID = "a" * 32
CONTENT = "Synthetic export data: café\n"
HASH = hashlib.sha256(CONTENT.encode("utf-8")).hexdigest()
CONTAINER_URL = "https://sttretest.blob.core.windows.net/export-draft?sp=rw&sig=private-sas-value"
PARAMETERS = {"phase": "read", "probe_id": PROBE_ID, "blob_name": "export-probe.txt", "content": CONTENT}


def result(**overrides):
    evidence = {"phase": "read", "probe": PROBE_ID, "sha256": HASH, **overrides}
    return {
        "properties": {
            "provisioningState": "Succeeded",
            "instanceView": {
                "executionState": "Succeeded",
                "exitCode": 0,
                "output": probe.MARKER + json.dumps(evidence),
            },
        }
    }


class ProbeEvidenceTests(unittest.TestCase):
    def check_result(self, resource):
        return probe.probe_result(resource=resource, phase="read", probe_id=PROBE_ID, expected_hash=HASH)

    def test_exact_phase_probe_and_content_hash_are_required(self):
        self.assertTrue(self.check_result(result()))
        for changed in ({"phase": "upload"}, {"probe": "other"}, {"sha256": "0" * 64}, {"extra": True}):
            with self.subTest(changed=changed), self.assertRaises(AssertionError):
                self.check_result(result(**changed))

    def test_successful_provisioning_is_not_executed_probe_evidence(self):
        self.assertFalse(self.check_result({"properties": {"provisioningState": "Succeeded"}}))
        pending = result()
        pending["properties"]["instanceView"]["executionState"] = "Running"
        self.assertFalse(self.check_result(pending))

    def test_a_failure_names_the_known_stage_only(self):
        # The output of a failed command can hold other text. Only the stage names go to the CI log.
        for output, stage in (
            (f"{probe.FAILED}review-file-hash\n", "review-file-hash"),
            (f"{probe.FAILED}tamper\n", "tamper"),
            (f"{probe.FAILED}secret-value\n", "unknown"),
            ("", "unknown"),
        ):
            failed = result()
            failed["properties"]["instanceView"].update(executionState="Failed", exitCode=1, output=output)
            with self.subTest(stage=stage), self.assertRaises(AssertionError) as caught:
                self.check_result(failed)
            self.assertEqual(str(caught.exception), f"Airlock probe failed: state=Failed, exitCode=1, stage={stage}")
            self.assertNotIn("secret-value", str(caught.exception))

    def test_a_non_zero_exit_after_success_names_its_stage(self):
        failed = result()
        failed["properties"]["instanceView"].update(exitCode=1, output=f"{probe.FAILED}upload\n")
        with self.assertRaisesRegex(AssertionError, "stage=upload"):
            self.check_result(failed)

    def test_failure_exit_error_or_terminal_status_cannot_pass(self):
        changes = (
            {"executionState": "Failed"},
            {"executionState": "Canceled"},
            {"executionState": "TimedOut"},
            {"exitCode": 1},
            {"exitCode": False},
            {"error": "failure with a token that must not be included"},
        )
        for changed in changes:
            resource = result()
            resource["properties"]["instanceView"].update(changed)
            with self.subTest(changed=changed), self.assertRaises(AssertionError) as raised:
                self.check_result(resource)
            self.assertNotIn("token", str(raised.exception))
        resource = result()
        resource["properties"]["provisioningState"] = "Failed"
        with self.assertRaises(AssertionError):
            self.check_result(resource)

    def test_missing_duplicate_malformed_or_extra_output_cannot_pass(self):
        valid = result()["properties"]["instanceView"]["output"]
        duplicate_key = valid.replace('"phase": "read"', '"phase": "upload", "phase": "read"')
        for output in (
            "",
            valid + "\n" + valid,
            "noise\n" + valid,
            valid + "\nnoise",
            probe.MARKER + "{",
            duplicate_key,
            None,
        ):
            resource = result()
            resource["properties"]["instanceView"]["output"] = output
            with self.subTest(output=output), self.assertRaises(AssertionError):
                self.check_result(resource)


class ProbeCommandTests(unittest.IsolatedAsyncioTestCase):
    def make_arm(self, *responses):
        return SimpleNamespace(request=AsyncMock(side_effect=responses), delete=AsyncMock())

    async def run_probe(self, arm, **overrides):
        await probe.run_probe(arm, vm_id=VM_ID, location="switzerlandnorth", **{**PARAMETERS, **overrides})

    async def test_upload_keeps_sas_in_protected_parameters_and_sends_exact_utf8(self):
        arm = self.make_arm({}, result(phase="upload"))
        await self.run_probe(arm, phase="upload", container_url=CONTAINER_URL)
        create = arm.request.call_args_list[0]
        properties = deepcopy(create.kwargs["body"]["properties"])
        protected = properties.pop("protectedParameters")
        self.assertEqual(protected, [{"name": "ContainerUrl", "value": CONTAINER_URL}])
        self.assertNotIn("private-sas-value", json.dumps(properties))
        self.assertEqual(properties["source"]["script"], probe.SCRIPT.read_text())
        values = {item["name"]: item["value"] for item in properties["parameters"]}
        self.assertEqual(base64.b64decode(values["ContentBase64"]), CONTENT.encode("utf-8"))
        self.assertFalse(base64.b64decode(values["ContentBase64"]).startswith(b"\xef\xbb\xbf"))
        self.assertEqual(values["ExpectedSha256"], HASH)
        self.assertTrue(properties["treatFailureAsDeploymentFailure"])
        arm.delete.assert_awaited_once_with(create.args[1], probe.COMPUTE_API)

    async def test_read_has_no_download_url_and_waits_for_execution(self):
        arm = self.make_arm({}, {"properties": {"provisioningState": "Succeeded"}}, result())
        with patch.object(probe.asyncio, "sleep", AsyncMock()) as sleep:
            await self.run_probe(arm)
        properties = arm.request.call_args_list[0].kwargs["body"]["properties"]
        self.assertNotIn("protectedParameters", properties)
        self.assertNotIn("ContainerUrl", [item["name"] for item in properties["parameters"]])
        sleep.assert_awaited_once_with(10)
        self.assertEqual(arm.request.call_args.kwargs, {"expand": True})
        arm.delete.assert_awaited_once()

    async def test_hash_mismatch_or_command_failure_still_removes_the_command(self):
        failed = {"properties": {"instanceView": {"executionState": "Failed", "exitCode": 1}}}
        for response in (result(sha256="0" * 64), failed):
            arm = self.make_arm({}, response)
            with self.subTest(response=response), self.assertRaises(AssertionError):
                await self.run_probe(arm)
            command = arm.request.call_args_list[0].args[1]
            arm.delete.assert_awaited_once_with(command, probe.COMPUTE_API)

    async def test_accepted_put_with_lost_response_still_removes_the_command(self):
        arm = self.make_arm(TimeoutError("create response lost"))
        with self.assertRaisesRegex(TimeoutError, "create response lost"):
            await self.run_probe(arm)
        command = arm.request.call_args.args[1]
        arm.delete.assert_awaited_once_with(command, probe.COMPUTE_API)

    async def test_work_timeout_cleans_up_before_returning(self):
        async def blocked_request(*args, **kwargs):
            await asyncio.Event().wait()

        arm = SimpleNamespace(request=AsyncMock(side_effect=blocked_request), delete=AsyncMock())
        with patch.object(probe, "PROBE_TIMEOUT_SECONDS", 0.02), self.assertRaises(TimeoutError):
            await self.run_probe(arm)
        arm.delete.assert_awaited_once_with(arm.request.call_args.args[1], probe.COMPUTE_API)

    async def test_repeated_cancellation_waits_for_cleanup(self):
        request_started = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_release = asyncio.Event()
        removed = asyncio.Event()

        async def request(*args, **kwargs):
            request_started.set()
            await asyncio.Event().wait()

        async def delete(*args):
            cleanup_started.set()
            await cleanup_release.wait()
            removed.set()

        arm = SimpleNamespace(request=AsyncMock(side_effect=request), delete=AsyncMock(side_effect=delete))
        task = asyncio.create_task(self.run_probe(arm))
        await request_started.wait()
        task.cancel()
        await cleanup_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        cleanup_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(removed.is_set())
        arm.delete.assert_awaited_once()

    async def test_invalid_parameters_never_create_a_command(self):
        cases = (
            {"phase": "download"},
            {"phase": "READ"},
            {"probe_id": "../../other"},
            {"blob_name": "../outside.txt"},
            {"blob_name": "folder/file.txt"},
            {"blob_name": "CON.txt"},
            {"blob_name": "file."},
            {"blob_name": "file:stream"},
            {"content": ""},
            {"content": "a" * 16385},
            {"content": b"data"},
            {"container_url": CONTAINER_URL},
            {"phase": "upload"},
        )
        for changed in cases:
            arm = self.make_arm()
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                await self.run_probe(arm, **changed)
            arm.request.assert_not_awaited()
            arm.delete.assert_not_awaited()
        for vm_id, location in ((VM_ID + "?other", "westeurope"), (VM_ID, "west europe")):
            arm = self.make_arm()
            with self.subTest(vm_id=vm_id, location=location), self.assertRaises(ValueError):
                await probe.run_probe(arm, vm_id=vm_id, location=location, **PARAMETERS)
            arm.request.assert_not_awaited()

    async def test_untrusted_or_malformed_sas_urls_fail_without_echoing_tokens(self):
        urls = (
            CONTAINER_URL.replace("https://", "http://"),
            CONTAINER_URL.replace("blob.core.windows.net", "blob.core.windows.net.evil.test"),
            CONTAINER_URL.replace("export-draft?", "export-draft/other?"),
            CONTAINER_URL.replace("export-draft?", "export--draft?"),
            CONTAINER_URL.replace("export-draft?", "%2e%2e?"),
            CONTAINER_URL.replace("sig=", "not-sig="),
            CONTAINER_URL + "#private-sas-value",
            CONTAINER_URL + "&sig=private-sas-value",
            CONTAINER_URL.replace("sttretest.blob", "user@sttretest.blob"),
            CONTAINER_URL.replace("windows.net/", "windows.net:443/"),
            "https://[invalid?sig=private-sas-value",
        )
        for url in urls:
            arm = self.make_arm()
            with self.subTest(url=url), self.assertRaises(ValueError) as raised:
                await self.run_probe(arm, phase="upload", container_url=url)
            self.assertNotIn("private-sas-value", str(raised.exception))
            arm.request.assert_not_awaited()


GONE = {"status": 404, "code": "ContainerNotFound"}
DENIED = {"status": 403, "code": "AuthorizationPermissionMismatch"}
TAMPER = {
    "phase": "tamper",
    "accepted_writes": 2,
    "definitive_writes": 150,
    "answered_writes": 190,
    "attempted_writes": 200,
    "start_delay_seconds": 0,
    "final": {"overwrite": DENIED, "add": GONE, "delete": GONE},
}


class TamperProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_tamper_probe_starts_at_the_given_time_and_returns_its_evidence(self):
        from datetime import datetime, timezone

        arm = SimpleNamespace(request=AsyncMock(side_effect=[{}, result(**TAMPER)]), delete=AsyncMock())
        start = datetime(2026, 10, 24, 1, 2, 3, tzinfo=timezone.utc)
        evidence = await probe.run_probe(
            arm,
            vm_id=VM_ID,
            location="switzerlandnorth",
            **{**PARAMETERS, "phase": "tamper"},
            container_url=CONTAINER_URL,
            start_at=start,
        )
        self.assertEqual(evidence["accepted_writes"], 2)
        properties = arm.request.call_args_list[0].kwargs["body"]["properties"]
        values = {item["name"]: item["value"] for item in properties["parameters"]}
        self.assertEqual(values["StartAt"], "2026-10-24T01:02:03Z")
        self.assertEqual(properties["timeoutInSeconds"], probe.TAMPER_TIMEOUT_SECONDS - 5 * 60)
        arm.delete.assert_awaited_once()

    async def test_only_a_tamper_probe_has_a_start_time(self):
        from datetime import datetime, timezone

        arm = SimpleNamespace(request=AsyncMock(), delete=AsyncMock())
        for phase, start in (("tamper", None), ("upload", datetime.now(timezone.utc))):
            with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "start time"):
                await probe.run_probe(
                    arm,
                    vm_id=VM_ID,
                    location="switzerlandnorth",
                    **{**PARAMETERS, "phase": phase},
                    container_url=CONTAINER_URL,
                    start_at=start,
                )
        arm.request.assert_not_awaited()

    def test_the_tamper_probe_and_the_case_use_the_same_refusals(self):
        import re

        from e2e_tests import test_airlock_export_review as export

        script = probe.SCRIPT.read_text()
        listed = re.search(r"^\$Refusals = (.+)$", script, re.M)
        self.assertIsNotNone(listed)
        refusals = (answer.strip("'").split(" ") for answer in listed.group(1).split(", "))
        self.assertEqual(tuple((int(status), code) for status, code in refusals), export.REFUSALS)
        # The write count and the final rounds of the probe use this one list.
        self.assertIn("if ($write.status -eq 201 -or (Test-Refusal $write)) { $definitive++ }", script)
        self.assertIn("$open = @($final.Values | Where-Object { -not (Test-Refusal $_) }).Count -gt 0", script)

    def test_the_tamper_probe_counts_only_writes_with_an_http_answer(self):
        script = probe.SCRIPT.read_text()
        # Send-Blob returns status 0 when no HTTP answer came back. Such a write is an attempt, not an answer.
        self.assertIn("if ($null -eq $answer) { return [ordered]@{status = 0; code = ''} }", script)
        self.assertIn("if ($write.status -ne 0) { $answered++ }", script)
        self.assertIn("$result.answered_writes = $answered", script)

    def test_tamper_evidence_needs_the_status_and_the_error_code_of_every_attempt(self):
        def check(**overrides):
            return probe.probe_result(
                resource=result(**{**TAMPER, **overrides}), phase="tamper", probe_id=PROBE_ID, expected_hash=HASH
            )

        self.assertEqual(check()["final"]["overwrite"], DENIED)
        # An answer without a storage error code has an empty code.
        self.assertEqual(
            check(final={"overwrite": GONE, "add": {"status": 0, "code": ""}, "delete": GONE})["phase"], "tamper"
        )
        self.assertEqual(check()["answered_writes"], 190)
        self.assertEqual(check()["definitive_writes"], 150)
        for key in ("answered_writes", "definitive_writes"):
            missing = {name: value for name, value in TAMPER.items() if name != key}
            with self.subTest(missing=key), self.assertRaises(AssertionError):
                probe.probe_result(resource=result(**missing), phase="tamper", probe_id=PROBE_ID, expected_hash=HASH)
        for overrides in (
            {"accepted_writes": -1},
            {"accepted_writes": "2"},
            {"answered_writes": -1},
            {"answered_writes": "190"},
            {"attempted_writes": -1},
            {"accepted_writes": 3, "attempted_writes": 2},
            {"accepted_writes": 3, "answered_writes": 2},
            {"answered_writes": 201},
            {"definitive_writes": -1},
            {"definitive_writes": "150"},
            {"definitive_writes": 191},
            {"accepted_writes": 151, "definitive_writes": 150, "answered_writes": 190},
            {"start_delay_seconds": "0"},
            {"final": {"overwrite": GONE, "add": GONE}},
            # A status without the storage error code does not show the cause of a refusal.
            {"final": {"overwrite": 404, "add": 404, "delete": 404}},
            {"final": {"overwrite": {"status": 404}, "add": GONE, "delete": GONE}},
            {"final": {"overwrite": {"status": "404", "code": "ContainerNotFound"}, "add": GONE, "delete": GONE}},
            {"final": {"overwrite": {"status": 404, "code": None}, "add": GONE, "delete": GONE}},
            {"final": {"overwrite": {**GONE, "extra": True}, "add": GONE, "delete": GONE}},
            # The case logs the error code. It must not hold other text from the VM.
            {"final": {"overwrite": {"status": 404, "code": "Container Not Found"}, "add": GONE, "delete": GONE}},
            {"final": {"overwrite": {"status": 404, "code": "ContainerNotFound\n"}, "add": GONE, "delete": GONE}},
            {"final": {"overwrite": {"status": 404, "code": "a" * 65}, "add": GONE, "delete": GONE}},
            {"sha256": "0" * 64},
            # The evidence must come from the tamper phase of this probe.
            {"phase": "read"},
            {"probe": "b" * 32},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(AssertionError):
                check(**overrides)


SUBSCRIPTION = "00000000-0000-4000-8000-000000000000"


class FailureReportTests(unittest.IsolatedAsyncioTestCase):
    async def report(self, error_type, call):
        import _pytest._code

        try:
            await call
        except error_type as error:
            # pytest shows the positional arguments of a frame in the failure report of the job log and the JUnit
            # file. The long style shows them for each frame of this module.
            info = _pytest._code.ExceptionInfo.from_exception(error)
            info.traceback = info.traceback.filter(lambda entry: Path(entry.path) == Path(probe.__file__))
            return str(info.getrepr(funcargs=True, style="long"))
        self.fail("The probe must fail")

    def test_the_run_command_resource_and_the_vm_id_are_keyword_only(self):
        import inspect

        for function, name in (
            (probe.probe_result, "resource"),
            (probe.validate_parameters, "vm_id"),
            (probe.run_probe, "vm_id"),
        ):
            with self.subTest(function=function.__name__):
                parameters = inspect.signature(function).parameters
                self.assertIs(parameters[name].kind, inspect.Parameter.KEYWORD_ONLY)
                # pytest also shows *args and **kwargs, so the keyword-only parameters must not go into them.
                self.assertFalse(
                    any(
                        parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
                        for parameter in parameters.values()
                    )
                )

    async def test_a_failed_probe_report_shows_no_view_of_the_run_command(self):
        failed = result()
        failed["properties"]["instanceView"].update(executionState="Failed", exitCode=1, output="Run Command view text")
        arm = SimpleNamespace(request=AsyncMock(side_effect=[{}, failed]), delete=AsyncMock())
        report = await self.report(
            AssertionError, probe.run_probe(arm, vm_id=VM_ID, location="switzerlandnorth", **PARAMETERS)
        )
        self.assertIn("Airlock probe failed: state=Failed", report)
        self.assertNotIn("Run Command view text", report)

    async def test_a_rejected_parameter_report_shows_no_vm_id(self):
        arm = SimpleNamespace(request=AsyncMock(), delete=AsyncMock())
        report = await self.report(ValueError, probe.run_probe(arm, vm_id=VM_ID, location="west europe", **PARAMETERS))
        self.assertIn("Expected an Azure region name", report)
        self.assertNotIn(SUBSCRIPTION, report)

    async def test_clean_up_notes_show_the_run_command_without_the_subscription_id(self):
        async def blocked(*args, **kwargs):
            await asyncio.Event().wait()

        async def delete(resource_id, api_version):
            # The ARM client puts the resource ID in its message.
            raise RuntimeError(f"ARM DELETE {resource_id} failed with HTTP 500")

        failed = result()
        failed["properties"]["instanceView"].update(executionState="Failed", exitCode=1)
        command = (
            "/subscriptions/<redacted>/resourceGroups/rg-tre-test-ws-1234"
            "/providers/Microsoft.Compute/virtualMachines/windowsvm1234/runCommands/airlock-probe-"
        )
        for name, responses, error in (
            ("failure", [{}, failed], AssertionError),
            ("cancellation", blocked, asyncio.CancelledError),
        ):
            with self.subTest(name=name):
                arm = SimpleNamespace(request=AsyncMock(side_effect=responses), delete=AsyncMock(side_effect=delete))
                task = asyncio.create_task(probe.run_probe(arm, vm_id=VM_ID, location="switzerlandnorth", **PARAMETERS))
                if error is asyncio.CancelledError:
                    while not arm.request.await_count:
                        await asyncio.sleep(0)
                    task.cancel()
                with self.assertRaises(error) as caught:
                    await task
                notes = "\n".join(caught.exception.__notes__)
                self.assertIn(f"Cleanup of {command}", notes)
                self.assertIn("ARM DELETE /subscriptions/<redacted>/resourceGroups/", notes)
                self.assertNotIn(SUBSCRIPTION, notes)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is required to run the probe script")
class ProbeScriptTests(unittest.TestCase):
    """Run the real probe script against a local storage double."""

    BLOB = "/draft/export-probe.txt"
    ADDED = "/draft/added-export-probe.txt"
    # The test clock starts 1 second before this time.
    START = "2026-10-24T01:02:03Z"
    # The doubles replace the private DNS check and the clock. They come before the main block.
    # The test clock moves only when the script sleeps, so the count of the requests does not depend on the speed of
    # the runner.
    MAIN = "\ntry {\n    if ($BlobName.EndsWith('.')"
    DOUBLES = (
        "\nfunction Assert-DraftUrl { return [Uri]$env:PROBE_TEST_URL }"
        f"\n$testTime = [DateTime]::Parse('{START}').ToUniversalTime().AddSeconds(-1)"
        "\nfunction Get-TestTime { return $script:testTime }"
        "\nfunction Start-Sleep([int]$Seconds, [int]$Milliseconds) {"
        "\n    $script:testTime = $script:testTime.AddSeconds($Seconds).AddMilliseconds($Milliseconds)"
        "\n}\n"
    )

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from urllib.parse import urlsplit

        self.requests = []
        test = self

        class Storage(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = urlsplit(self.path).path
                status, code = test.respond(self.command, path)
                test.requests.append((self.command, path, status))
                if not status:
                    # Status 0 closes the connection without an HTTP answer.
                    return
                self.send_response(status)
                if code:
                    self.send_header("x-ms-error-code", code)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_PUT = do_DELETE = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Storage)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def answer_with(self, *answers):
        """Give these answers to the requests of the script, in this order. The last answer repeats."""
        self.requests.clear()
        self.respond = lambda method, path: answers[min(len(self.requests), len(answers) - 1)]

    def run_script(self, phase, *extra):
        import os
        import subprocess
        import tempfile

        source = probe.SCRIPT.read_text()
        for old, new in (
            (self.MAIN, self.DOUBLES + self.MAIN),
            # One write each 0.5 seconds gives 10 writes.
            ("$TamperSeconds = 120\n", "$TamperSeconds = 5\n"),
        ):
            self.assertEqual(source.count(old), 1, old)
            source = source.replace(old, new)
        source = source.replace("[DateTime]::UtcNow", "(Get-TestTime)")
        # The script must read the time from the test clock only.
        for clock in ("UtcNow", "::Now", "Get-Date"):
            self.assertNotIn(clock, source)
        environment = {name: value for name, value in os.environ.items() if "proxy" not in name.lower()}
        environment["PROBE_TEST_URL"] = f"http://127.0.0.1:{self.server.server_address[1]}/draft?sig=test"
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "airlock_probe.ps1"
            script.write_text(source)
            completed = subprocess.run(
                ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script), "-Phase", phase]
                + ["-ProbeId", PROBE_ID, "-BlobName", "export-probe.txt", "-ExpectedSha256", HASH]
                + ["-ContentBase64", base64.b64encode(CONTENT.encode()).decode(), "-ContainerUrl", "unused", *extra],
                env=environment,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        lines = completed.stdout.strip().splitlines()
        return completed.returncode, lines[-1] if lines else completed.stderr

    def test_the_upload_waits_for_the_draft_container_until_its_deadline(self):
        missing = (404, "ContainerNotFound")
        # The role condition of the signer reads the container metadata. Before the container exists it can refuse.
        not_ready = (403, "AuthorizationPermissionMismatch")
        # The upload tries again each 10 seconds for 5 minutes, so the last of 31 requests comes at the deadline.
        for name, answers, passes, requests in (
            ("container appears", [not_ready, missing, not_ready, (201, None)], True, 4),
            ("access stays refused", [not_ready], False, 31),
            ("other refusal", [(403, "AuthorizationFailure")], False, 1),
            ("refusal without a code", [(403, None)], False, 1),
        ):
            with self.subTest(name=name):
                self.answer_with(*answers)
                code, line = self.run_script("upload")
                if passes:
                    self.assertEqual(code, 0, line)
                    self.assertEqual(
                        json.loads(line.removeprefix(probe.MARKER)),
                        {"phase": "upload", "probe": PROBE_ID, "sha256": HASH},
                    )
                    self.assertEqual([status for *_, status in self.requests], [403, 404, 403, 201])
                else:
                    self.assertEqual((code, line), (1, f"{probe.FAILED}upload"))
                self.assertEqual(len(self.requests), requests)
                self.assertTrue(all(request[:2] == ("PUT", self.BLOB) for request in self.requests))

    def test_the_tamper_probe_counts_accepts_and_refusals_apart_from_other_answers(self):
        gone, denied = (404, "ContainerNotFound"), (403, "AuthorizationPermissionMismatch")
        window = [
            (500, "InternalError"),
            (429, None),
            (201, None),
            denied,
            (503, "ServerBusy"),
            gone,
            # Status 0 is a write without an HTTP answer.
            (0, None),
            # These answers have the status of a refusal, but the cause can end or is not the access of the SAS.
            (409, "PendingCopyOperation"),
            (409, "ContainerBeingDeleted"),
            (403, "AuthorizationFailure"),
        ]
        # The first two final rounds have an answer that is not a refusal, so the probe tries the three requests again.
        rounds = [
            *((409, "PendingCopyOperation"), gone, gone),
            # The storage gives this answer to a delete with access, if the blob is not there.
            *(denied, gone, (404, "BlobNotFound")),
            *(denied, gone, denied),
        ]
        self.answer_with(*window, *rounds)
        code, line = self.run_script("tamper", "-StartAt", self.START)
        self.assertEqual(code, 0, line)
        final = [("PUT", self.BLOB), ("PUT", self.ADDED), ("DELETE", self.BLOB)]
        self.assertEqual(
            self.requests,
            [("PUT", self.BLOB, status) for status, _ in window]
            + [(*request, status) for request, (status, _) in zip(final * 3, rounds)],
        )
        evidence = json.loads(line.removeprefix(probe.MARKER))
        self.assertEqual(
            evidence,
            {
                "phase": "tamper",
                "probe": PROBE_ID,
                "sha256": HASH,
                "accepted_writes": 1,
                "definitive_writes": 3,
                "answered_writes": 9,
                "attempted_writes": 10,
                "start_delay_seconds": 0,
                "final": {"overwrite": DENIED, "add": GONE, "delete": DENIED},
            },
        )
        self.assertIs(probe.tamper_evidence(evidence, PROBE_ID, HASH), evidence)

    def test_a_conflict_that_does_not_end_gives_no_refusal(self):
        from e2e_tests import test_airlock_export_review as export

        # This answer says that the request met a conflict. It does not say that the old SAS lost access.
        self.answer_with((409, "PendingCopyOperation"))
        code, line = self.run_script("tamper", "-StartAt", self.START)
        self.assertEqual(code, 0, line)
        evidence = probe.tamper_evidence(json.loads(line.removeprefix(probe.MARKER)), PROBE_ID, HASH)
        self.assertEqual(
            [
                evidence[count]
                for count in ("attempted_writes", "answered_writes", "definitive_writes", "accepted_writes")
            ],
            [10, 10, 0, 0],
        )
        # The probe tries the three final requests again each 15 seconds until its 10-minute deadline.
        self.assertEqual(len(self.requests), 10 + 40 * 3)
        pending = {"status": 409, "code": "PendingCopyOperation"}
        self.assertEqual(evidence["final"], {"overwrite": pending, "add": pending, "delete": pending})
        self.assertNotIn((409, "PendingCopyOperation"), export.REFUSALS)
