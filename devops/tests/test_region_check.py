"""Run the capacity checker's lifecycle without Azure credentials or Terraform."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "region_check"))
import region_check as runner  # noqa: E402


class RegionCheckTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        for redirection in (redirect_stdout, redirect_stderr):
            context = redirection(self.output)
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)
        self.azure = Mock(subscription="11111111-2222-3333-4444-555555555555", tenant="tenant")
        self.probe_id = "0123456789abcdef"
        self.route = f"resourceGroups/rg-capacity-{self.probe_id}"
        self.group = {
            "id": f"/subscriptions/{self.azure.subscription}/{self.route}",
            "location": "UK South",
            "tags": {"probe_id": self.probe_id, "purpose": "azuretre-capacity-check"},
        }
        self.args = ["--subscription", self.azure.subscription, "--region", "uksouth"]

    def test_read_only_by_default_and_blocked_regions_skip_apply(self):
        with patch.object(runner, "Azure", return_value=self.azure), patch.object(runner, "deploy") as deploy:
            with patch.object(runner, "check_region", return_value=([], [])) as check:
                self.assertEqual(runner.main(self.args), 0)
                check.assert_called_once_with(self.azure.get, "uksouth", "Standard_B2as_v2", 3)
                self.assertIn("Allocation untested", self.output.getvalue())
            with patch.object(runner, "check_region", return_value=([], ["Cosmos DB restricted"])) as check:
                self.assertEqual(runner.main(self.args + ["--vm-sku", "Standard_B2s_v2", "--deploy", "--core-only"]), 1)
                check.assert_called_once_with(self.azure.get, "uksouth", "Standard_B2s_v2", 2)
            deploy.assert_not_called()

    def test_deploy_needs_explicit_region(self):
        with self.assertRaises(SystemExit) as error:
            runner.main(["--subscription", "example", "--deploy"])
        self.assertEqual(error.exception.code, 2)

    def test_known_policy_blocks_west_europe_even_with_sufficient_quota(self):
        self.azure.get.return_value = {"value": [{"name": "sys.blockwesteurope", "properties": {}}]}
        with patch.object(runner, "check_region", return_value=([], [])):
            self.assertFalse(runner.inspect_region(self.azure, "westeurope", "Standard_B2s_v2", 3))
        self.assertIn("sys.blockwesteurope", self.output.getvalue())

    @staticmethod
    def fake_setup(command, *, cwd, **kwargs):
        if command[0] == "ssh-keygen":
            (cwd / "key").write_text("unused")
            (cwd / "key.pub").write_text("test public key")
        elif command[:2] != ["terraform", "init"]:
            raise AssertionError(command)

    def run_probe(self, responses, apply_error=None):
        self.azure.get.side_effect = responses
        self.applied = False

        def fake_apply(directory, env):
            self.applied = True
            self.directory = directory
            for filename in ("main.tf", "variables.tf", "outputs.tf", ".terraform.lock.hcl"):
                self.assertEqual((directory / filename).read_bytes(), (runner.TERRAFORM / filename).read_bytes())
            self.assertFalse((directory / "key").exists())
            self.assertNotIn("TF_CLI_ARGS_apply", env)
            self.assertNotIn("ARM_CLIENT_ID", env)
            values = json.loads((directory / "terraform.tfvars.json").read_text())
            self.assertEqual(values["subscription_id"], self.azure.subscription)
            self.assertEqual(values["probe_id"], self.probe_id)
            self.assertEqual(values["vm_sku"], "Standard_B2s_v2")
            if apply_error:
                raise apply_error

        with (
            patch.object(runner.secrets, "token_hex", return_value=self.probe_id),
            patch.object(runner.subprocess, "run", side_effect=self.fake_setup),
            patch.object(runner, "apply", side_effect=fake_apply),
            patch.dict(os.environ, {"TF_CLI_ARGS_apply": "-destroy", "ARM_CLIENT_ID": "inherited"}),
            patch.object(runner.time, "sleep"),
        ):
            runner.deploy(self.azure, "uksouth", "Standard_B2s_v2", True)

    def test_success_verifies_instance_then_waits_for_group_to_disappear(self):
        instances = {"value": [{"properties": {"provisioningState": "Succeeded"}}]}
        self.run_probe([None, instances, self.group, self.group, None])
        self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")
        self.assertEqual(self.azure.get.call_count, 5)
        self.assertFalse(self.directory.exists())

    def test_no_instance_is_a_failed_allocation_even_after_apply_succeeds(self):
        with self.assertRaisesRegex(RuntimeError, "scale set instance"):
            self.run_probe([None, {"value": []}, self.group, None])
        self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")

    def test_cleanup_after_partial_failure_timeout_and_interruption(self):
        for error in (RuntimeError("409"), KeyboardInterrupt(), subprocess.TimeoutExpired("terraform", 1800)):
            with self.subTest(error=error), self.assertRaises(type(error)):
                self.azure.reset_mock()
                self.run_probe([None, self.group, None], error)
            self.azure.request.assert_called_once_with(self.route + runner.GROUP_API, method="DELETE")
            self.assertFalse(self.directory.exists())

    def test_existing_group_never_reused(self):
        with self.assertRaisesRegex(RuntimeError, "reuse"):
            self.run_probe([self.group])
        self.assertFalse(self.applied)
        self.azure.request.assert_not_called()

    def test_late_create_and_temporary_delete_conflict(self):
        self.azure.request.side_effect = [runner.TransientError("409"), None]
        with self.assertRaisesRegex(RuntimeError, "partial"):
            self.run_probe([None, None, self.group, self.group, None], RuntimeError("partial"))
        self.assertEqual(self.azure.request.call_args_list, [call(self.route + runner.GROUP_API, method="DELETE")] * 2)

    def test_retry_checks_ownership_again(self):
        self.azure.request.side_effect = runner.TransientError("429")
        with self.assertRaisesRegex(runner.CleanupError, "Refusing deletion"):
            self.run_probe([None, self.group, {**self.group, "tags": {}}], RuntimeError("partial"))
        self.azure.request.assert_called_once()

    def test_foreign_groups_never_deleted(self):
        for changes in ({"id": "/other"}, {"tags": {}}, {"location": "other"}, {"tags": {"probe_id": "other"}}):
            with self.subTest(changes=changes), self.assertRaisesRegex(runner.CleanupError, "Refusing deletion"):
                self.run_probe([None, {**self.group, **changes}], RuntimeError("partial"))
        self.azure.request.assert_not_called()

    def test_unconfirmed_cleanup_aborts_remaining_regions(self):
        with (
            patch.object(runner, "Azure", return_value=self.azure),
            patch.object(runner, "inspect_region", return_value=True),
            patch.object(runner, "deploy", side_effect=runner.CleanupError("check group")) as deploy,
            self.assertRaises(runner.CleanupError),
        ):
            runner.main(self.args + ["swedencentral", "--deploy"])
        self.assertEqual(deploy.call_args_list, [call(self.azure, "uksouth", "Standard_B2as_v2", True)])

    def test_pagination_rejects_another_subscription(self):
        client = runner.Azure.__new__(runner.Azure)
        client.root = runner.ARM + "subscriptions/one/"
        client.request = Mock(return_value={"value": [], "nextLink": runner.ARM + "subscriptions/two/other"})
        with self.assertRaisesRegex(RuntimeError, "outside"):
            client.get("providers/Microsoft.Compute/skus")
        client.request.assert_called_once()

    def test_only_resource_group_not_found_confirms_cleanup(self):
        client = runner.Azure.__new__(runner.Azure)
        client.root, client.context, client.refresh, client.token = (
            runner.ARM + "subscriptions/one/",
            None,
            float("inf"),
            "mock",
        )
        with patch.object(runner, "urlopen") as request:
            for route in ("file:///tmp", "https://other", "providers/../other"):
                with self.assertRaises(ValueError):
                    client.get(route)
            request.assert_not_called()
            route = self.route + runner.GROUP_API
            for code in ("SubscriptionNotFound", "ResourceGroupNotFound"):
                body = io.BytesIO(json.dumps({"error": {"code": code}}).encode())
                request.side_effect = runner.HTTPError(client.root + route, 404, "missing", {}, body)
                if code == "SubscriptionNotFound":
                    with self.assertRaisesRegex(RuntimeError, code):
                        client.get(route)
                else:
                    self.assertIsNone(client.get(route))
