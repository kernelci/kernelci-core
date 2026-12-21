# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise the production image handoff without a registry or cluster."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64


def workflow(name):
    file = ROOT / ".github" / "workflows" / f"{name}.yml"
    return yaml.load(file.read_text(), Loader=yaml.BaseLoader)


def executable(path, script):
    path.write_text("#!/bin/bash\nset -eu\n" + script)
    path.chmod(0o755)


class ProductionWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.prod = workflow("production")
        self.jobs = self.prod["jobs"]
        self.images = workflow("docker_images")
        self.matrix = self.images["jobs"]["docker-misc-build"]
        self.deploy = self.jobs["deploy-k8s-production"]["steps"]

    def test_preflight_precedes_tagging_and_the_same_sources_are_used(self):
        self.assertEqual(list(self.prod["on"]), ["workflow_dispatch"])
        self.assertEqual(
            self.prod["concurrency"]["cancel-in-progress"], "false"
        )
        first = self.jobs["discord-notify-start"]["if"]
        self.assertIn("github.repository == 'kernelci/kernelci-core'", first)
        self.assertIn("github.ref == 'refs/heads/main'", first)
        gate = self.jobs["check-production"]
        self.assertEqual(gate["needs"], "discord-notify-start")
        self.assertEqual(
            gate["steps"][-1]["run"],
            "bash kubernetes/helm/deploy.sh check-update",
        )
        build = self.jobs["call-docker-build"]
        for repo in ("core", "api", "pipeline"):
            job = f"tag-{repo}"
            self.assertEqual(self.jobs[job]["needs"], "check-production")
            self.assertIn(job, build["needs"])
        refs = build["with"]
        self.assertEqual(refs["CORE_REF"], "${{ github.sha }}")
        self.assertEqual(
            refs["API_REF"], "${{ needs.tag-api.outputs.revision }}"
        )
        self.assertEqual(
            refs["PIPELINE_REF"], "${{ needs.tag-pipeline.outputs.revision }}"
        )
        checkouts = {
            s["with"]["repository"]: s["with"]["ref"]
            for s in self.deploy
            if s.get("uses", "").startswith("actions/checkout@")
        }
        self.assertEqual(
            checkouts["kernelci/kernelci-deploy"],
            "${{ needs.check-production.outputs.deploy_sha }}",
        )
        self.assertEqual(
            checkouts["kernelci/kernelci-pipeline"], refs["PIPELINE_REF"]
        )

    def test_missing_revision_cannot_fall_back_to_a_branch(self):
        mirror = self.images["jobs"]["mirror-base-images"]["steps"]
        for step in (mirror[0], self.deploy[0]):
            env = dict.fromkeys(step["env"], "a" * 40)
            command = ["bash", "-ec", step["run"]]
            subprocess.run(command, env=env, check=True)
            for key in env:
                with self.subTest(key=key):
                    result = subprocess.run(command, env={**env, key: ""})
                    self.assertNotEqual(result.returncode, 0)

    def run_publish(self, tag, digests):
        # Use the real KCI image naming command. Stub build, push and inspect.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        for name in ("core", "api", "pipeline"):
            (work / f"kernelci-{name}").mkdir()
        executable(
            work / "git",
            """
[[ "$*" == "rev-parse HEAD" ]]
echo "${PWD##*-}-head"
""",
        )
        executable(
            work / "kernelci-core/kci",
            """
case "$1 $2" in
    "docker name") exec "$PYTHON" "$KCI" "$@" ;;
    "docker build") echo "$*" > ../build ;;
    *) exit 1 ;;
esac
""",
        )
        executable(
            work / "docker",
            """
case "$1" in
    tag) [[ "$2" == "ghcr.io/$3" ]] ;;
    push) echo "$2" > ../pushed ;;
    image) [[ "$2" == inspect && "$3" == "$(cat ../pushed)" ]]
           echo "$DIGESTS" ;;
    *) exit 1 ;;
esac
""",
        )
        step = next(s for s in self.matrix["steps"] if s.get("id") == "publish")
        self.assertIn(
            f"kernelci {tag}", self.matrix["strategy"]["matrix"]["kcicmd"]
        )
        command = step["run"].replace("${{ matrix.kcicmd }}", f"kernelci {tag}")
        output = work / "output"
        output.touch()
        result = subprocess.run(
            ["bash", "-ec", command],
            env={
                "PATH": str(work) + os.pathsep + os.environ["PATH"],
                "HOME": str(work),
                "KCI": str(ROOT / "kci"),
                "PYTHON": sys.executable,
                "BASE_IMAGE_REGISTRY": "registry.invalid",
                "GITHUB_OUTPUT": str(output),
                "DIGESTS": digests,
            },
            cwd=work,
            text=True,
            capture_output=True,
        )
        self.assertEqual(
            (work / "pushed").read_text().strip(), f"kernelci/kernelci:{tag}"
        )
        for repo in ("core", "api", "pipeline"):
            self.assertIn(
                f"{repo}_rev={repo}-head", (work / "build").read_text()
            )
        return result, output.read_text()

    def test_each_image_exports_its_own_hub_digest_to_helm(self):
        outputs = self.images["on"]["workflow_call"]["outputs"]
        command = "bash kubernetes/helm/deploy.sh update"
        update = next(s for s in self.deploy if s.get("run") == command)
        env = update["env"]
        self.assertEqual(
            env["PIPELINE_CHECKOUT_DIR"],
            "${{ github.workspace }}/kernelci-pipeline",
        )
        for tag in ("api", "pipeline", "lava-callback"):
            with self.subTest(tag=tag):
                key = tag.removeprefix("lava-") + "_digest"
                digests = "ghcr.io/kernelci/kernelci@sha256:" + "b" * 64
                result, output = self.run_publish(
                    tag, digests + "\nkernelci/kernelci@" + DIGEST
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, f"{key}={DIGEST}\n")
                self.assertEqual(
                    self.matrix["outputs"][key],
                    "${{ steps.publish.outputs." + key + " }}",
                )
                self.assertEqual(
                    outputs[key]["value"],
                    "${{ jobs.docker-misc-build.outputs." + key + " }}",
                )
                variable = tag.upper().replace("-", "_") + "_IMAGE_DIGEST"
                self.assertEqual(
                    env[variable],
                    "${{ needs.call-docker-build.outputs." + key + " }}",
                )

    def test_missing_malformed_and_ambiguous_digests_stop_publication(self):
        hub = "kernelci/kernelci@"
        for digests in (
            "ghcr.io/" + hub + DIGEST,
            hub + "latest",
            (hub + DIGEST + "\n") * 2,
        ):
            with self.subTest(digests=digests):
                result, output = self.run_publish("api", digests)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(output, "")
