"""Run a manual capacity check on a GitHub-hosted runner."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

from region_check import Azure, CleanupError, cleanup, deploy, inspect_region, interrupt
from report import Report


def regions(first, more, location):
    if first == "ci-location":
        if not location:
            raise ValueError("The CICD environment has no LOCATION")
        first = location
    entries = [first if first != "none" else "", *more.split(",")]
    codes = list(dict.fromkeys(item.strip().lower() for item in entries if item.strip()))
    if not codes or not all(re.fullmatch("[a-z][a-z0-9]{1,39}", code) for code in codes):
        raise ValueError("Select a region or enter Azure region codes separated by commas")
    return codes


class Workflow(Report):
    """Keep recovery information private on this runner, separate from the public report."""

    def __init__(self, region):
        super().__init__(region, include_workspace=True)
        self.cleanup_status = "Not needed"
        run = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
        self.owner = f"{os.environ['GITHUB_REPOSITORY_ID']}-{run}"
        self.marker = Path(os.environ["RUNNER_TEMP"]) / f"capacity-{run}-{region}.id"

    def record(self, probe_id):
        with self.marker.open("x") as record:
            record.write(probe_id)
        self.cleanup_status = "Unconfirmed"

    def confirm_cleanup(self):
        self.marker.unlink()
        self.cleanup_status = "Verified absent"

    def recover(self):
        if not self.marker.exists():
            return
        probe_id = self.marker.read_text()
        if not re.fullmatch("[0-9a-f]{16}", probe_id):
            raise ValueError("Invalid recovery record")
        cleanup(Azure(os.environ["AZURE_SUBSCRIPTION_ID"]), probe_id, self.region, self.owner)
        self.confirm_cleanup()
        self.publish("Interrupted or incomplete", False)

    def publish(self, outcome, success):
        # Only allowlisted labels and region codes may enter public artifacts.
        suffix = "ok" if success else "failed"
        directory = Path(os.environ["RUNNER_TEMP"]) / "capacity-summary"
        directory.mkdir(exist_ok=True)
        (directory / f"{self.region}-{suffix}.md").write_text(self.render(outcome, self.cleanup_status))
        data = {
            "outcome": outcome,
            "cleanup": self.cleanup_status,
            "rows": list(self.rows()),
            "notes": sorted(self.notes),
        }
        (directory / f"{self.region}.json").write_text(json.dumps(data))

    def run(self, mode):
        if mode not in ("check", "deploy"):
            raise ValueError("Choose check or deploy")
        outcome = "Preflight failed"
        success = False
        try:
            azure = Azure(os.environ["AZURE_SUBSCRIPTION_ID"])
            sku = os.environ["CI_VM_SKU"]
            if not inspect_region(azure, self.region, sku, 3, self):
                outcome = "Blocked before deployment"
            elif mode == "check":
                outcome = "No known blocker found. Allocation untested."
                success = True
            else:
                outcome = "Allocation unconfirmed"
                deploy(azure, self.region, sku, True, workflow=self)
                outcome = "Allocated"
                success = True
        except CleanupError:
            # Let the recovery step retry. Never start another region on uncertain cleanup.
            raise
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            # Collect every region's results before the summary job sets the final status.
            if self.cleanup_status == "Unconfirmed":
                raise
        finally:
            self.publish(outcome, success)


def main(command):
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch":
        raise RuntimeError("Capacity checks require a manual workflow dispatch")
    if command == "regions":
        selected = regions(os.environ["REGION"], os.environ.get("MORE_REGIONS", ""), os.environ.get("CI_LOCATION", ""))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"regions={json.dumps(selected)}", file=output)
        return
    region = os.environ["REGION"]
    if not re.fullmatch("[a-z][a-z0-9]{1,39}", region):
        raise ValueError("Invalid region code")
    workflow = Workflow(region)
    if command == "recover":
        workflow.recover()
    elif command == "probe":
        workflow.run(os.environ["MODE"])
    else:
        raise ValueError("Unknown operation")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    main(sys.argv[1])
