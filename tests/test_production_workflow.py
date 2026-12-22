# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise the production image handoff without a registry or cluster."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64


def workflow(name):
    """Read an Actions workflow without interpreting 'on' as a boolean."""
    file = ROOT / ".github" / "workflows" / f"{name}.yml"
    return yaml.load(file.read_text(), Loader=yaml.BaseLoader)


def executable(path, script):
    """Make a shell stub for an external command."""
    path.write_text("#!/bin/bash\nset -eu\n" + script)
    path.chmod(0o755)


class ProductionWorkflowTests(unittest.TestCase):
    """Verify the deployment inputs and image publication contract."""

    def setUp(self):
        self.prod = workflow("production")
        self.jobs = self.prod["jobs"]
        self.images = workflow("docker_images")
        self.prepare = self.images["jobs"]["prepare"]
        self.matrix = self.images["jobs"]["build"]
        self.deploy = self.jobs["deploy-k8s-production"]["steps"]

    def test_preflight_precedes_tagging_and_the_same_sources_are_used(self):
        """The tagged, built and deployed revisions must match."""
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
        sources = {s["id"]: s for s in self.prepare["steps"] if "id" in s}
        for repo in ("core", "api", "pipeline"):
            ref = repo.upper() + "_REF"
            self.assertEqual(
                sources[repo]["with"]["ref"],
                "${{ inputs." + ref + " || env.USER_GIT_BRANCH }}",
            )
            self.assertEqual(
                sources["render"]["env"][repo.upper() + "_REV"],
                "${{ steps." + repo + ".outputs.commit }}",
            )

    def test_missing_revision_cannot_fall_back_to_a_branch(self):
        """Missing production inputs must fail before publication."""
        mirror = self.images["jobs"]["mirror-base-images"]["steps"]
        for step in (mirror[0], self.deploy[0]):
            env = dict.fromkeys(step["env"], "a" * 40)
            command = ["bash", "-ec", step["run"]]
            subprocess.run(command, env=env, check=True)
            for key in env:
                with self.subTest(key=key):
                    result = subprocess.run(
                        command, env={**env, key: ""}, check=False
                    )
                    self.assertNotEqual(result.returncode, 0)

    def render(self, branch="main", skip=False):
        """Run the actual workflow command against the local templates."""
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        core = work / "kernelci-core"
        core.mkdir()
        (core / "config").symlink_to(ROOT / "config")
        executable(core / "kci", 'exec "$PYTHON" "$KCI" "$@"')
        steps = self.prepare["steps"]
        step = next(s for s in steps if s.get("id") == "render")
        output = work / "output"
        env = {
            "PATH": os.environ["PATH"],
            "KCI": str(ROOT / "kci"),
            "PYTHON": sys.executable,
            "USER_GIT_OWNER": "kernelci",
            "USER_GIT_BRANCH": branch,
            "BASE_IMAGE_REGISTRY": "registry.invalid",
            "SKIP_COMPILER_IMAGES": str(skip).lower(),
            "GITHUB_OUTPUT": str(output),
            "CORE_REV": "c" * 40,
            "API_REV": "a" * 40,
            "PIPELINE_REV": "b" * 40,
        }
        subprocess.run(
            ["bash", "-ec", step["run"]], env=env, cwd=core, check=True
        )
        groups = json.loads(output.read_text().removeprefix("groups="))
        plans = work / "plans"
        self.assertCountEqual(groups, [p.name for p in plans.iterdir()])
        return plans, self.check_plans(plans, groups, env)

    def check_plans(self, plans, groups, env):
        """Every tag has one recipe and uses the selected revisions."""
        tags = []
        for group in groups:
            directory = plans / group
            bake = json.loads((directory / "docker-bake.json").read_text())
            self.assertCountEqual(
                bake["group"]["default"]["targets"], bake["target"]
            )
            for target in bake["target"].values():
                self.assertTrue((directory / target["dockerfile"]).is_file())
                args = target["args"]
                self.assertEqual(
                    args["BASE_IMAGE_REGISTRY"], env["BASE_IMAGE_REGISTRY"]
                )
                for repo in ("core", "api", "pipeline"):
                    self.assertEqual(
                        args[f"{repo}_rev"], env[f"{repo.upper()}_REV"]
                    )
                tags.extend(target["tags"])
        self.assertEqual(len(tags), len(set(tags)))
        return set(tags)

    def test_bake_targets_share_expensive_dockerfile_steps(self):
        """Keep common installs before the first differing instruction."""
        plans, _ = self.render()
        for group, pattern, shared in (
            ("kernelci", "*", "WORKDIR /home/kernelci"),
            ("gcc-forky-x86", "*", "pip3 install dtschema"),
            ("gcc-16-arm", "*-arm64-*", "gcc-16-aarch64-linux-gnu"),
            ("clang-23-arm", "*", "clang-23 lld-23 llvm-23"),
        ):
            with self.subTest(group=group):
                recipes = [
                    p.read_text().strip().splitlines()
                    for p in (plans / group).glob(pattern + ".Dockerfile")
                ]
                self.assertGreater(len(recipes), 1)
                common = "\n".join(os.path.commonprefix(recipes))
                self.assertIn("pip install .[dev]", common)
                self.assertIn("tuxmake==", common)
                self.assertIn(shared, common)

    def test_staging_builds_the_same_images_and_can_skip_compilers(self):
        """Staging changes the prefix and keeps both KUnit targets on skip."""
        staging = workflow("staging")["jobs"]["call-docker-build"]["with"]
        self.assertEqual(
            staging["SKIP_COMPILER_IMAGES"],
            "${{ inputs.SKIP_COMPILER_IMAGES }}",
        )
        self.assertEqual(self.prepare["needs"], "mirror-base-images")
        self.assertEqual(self.matrix["needs"], "prepare")
        self.assertEqual(self.matrix["strategy"]["fail-fast"], "false")
        self.assertEqual(
            self.matrix["strategy"]["matrix"]["group"],
            "${{ fromJSON(needs.prepare.outputs.groups) }}",
        )
        _, production = self.render()
        _, full = self.render(staging["GIT_BRANCH"])
        plans, misc = self.render(staging["GIT_BRANCH"], skip=True)
        prefix = "ghcr.io/kernelci/"
        self.assertEqual(
            full, {s.replace(prefix, prefix + "staging-") for s in production}
        )
        self.assertTrue(misc < full)
        for version in (14, 16):
            gcc = f"{prefix}staging-gcc-{version}:"
            self.assertIn(gcc + "x86-kunit-kernelci", misc)
            self.assertIn(gcc + "arm64-perf-kernelci", full - misc)
            self.assertIn(gcc + "x86-kselftest-kernelci", full - misc)
        self.assertTrue(
            all("-kselftest-" in s or "-perf-" in s for s in full - misc)
        )
        result, output, pushed = self.run_publish(plans / "kernelci")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kernelci/staging-kernelci:api", pushed)
        self.assertEqual(output, "")
        pipeline = "kernelci/staging-kernelci:pipeline"
        self.assertNotIn(pipeline, pushed)
        result, output, pushed = self.run_publish(plans / "pipeline")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pushed, ["ghcr.io/" + pipeline, pipeline])
        self.assertEqual(output, "")

    def run_publish(self, directory, digests="", fail=""):
        """Run publication with a fake registry and no retry delay."""
        executable(directory / "sleep", 'echo "$1" >> delays')
        executable(
            directory / "docker",
            """
case "$1" in
    tag) [[ "$2" == "ghcr.io/$3" ]] ;;
    push) echo "$2" >> pushed
          [[ "$2" != "$FAIL" ]] ;;
    image) [[ "$2" == inspect && "$3" == "$(tail -n 1 pushed)" ]]
           case "$3" in
             kernelci/kernelci:api) echo "$DIGESTS" ;;
             kernelci/kernelci:pipeline)
                 echo "docker.io/kernelci/kernelci@$PIPELINE_DIGEST" ;;
             kernelci/kernelci:lava-callback)
                 echo "kernelci/kernelci@$CALLBACK_DIGEST" ;;
             *) exit 1 ;;
           esac ;;
    *) exit 1 ;;
esac
""",
        )
        steps = self.matrix["steps"]
        step = next(s for s in steps if s.get("id") == "publish")
        output = directory / "output"
        output.write_text("")
        (directory / "pushed").write_text("")
        result = subprocess.run(
            ["bash", "-ec", step["run"]],
            env={
                "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                "GITHUB_OUTPUT": str(output),
                "DIGESTS": digests,
                "PIPELINE_DIGEST": "sha256:" + "c" * 64,
                "CALLBACK_DIGEST": "sha256:" + "d" * 64,
                "FAIL": fail,
            },
            cwd=directory,
            text=True,
            capture_output=True,
            check=False,
        )
        return (
            result,
            output.read_text(),
            (directory / "pushed").read_text().splitlines(),
        )

    def test_each_image_exports_its_own_hub_digest_to_helm(self):
        """Use Docker Hub digests for all three services in one group."""
        command = "bash kubernetes/helm/deploy.sh update"
        env = next(s["env"] for s in self.deploy if s.get("run") == command)
        outputs = self.images["on"]["workflow_call"]["outputs"]
        self.assertEqual(
            env["PIPELINE_CHECKOUT_DIR"],
            "${{ github.workspace }}/kernelci-pipeline",
        )
        plans, _ = self.render()
        digests = "ghcr.io/kernelci/kernelci@sha256:" + "b" * 64
        result, output, pushed = self.run_publish(
            plans / "kernelci", digests + "\nkernelci/kernelci@" + DIGEST
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        images = [
            "kernelci/kernelci" + tag
            for tag in ("", ":api", ":pipeline", ":lava-callback")
        ]
        self.assertCountEqual(
            pushed, images + ["ghcr.io/" + name for name in images]
        )
        actual = dict(line.split("=") for line in output.splitlines())
        for tag, digit in (
            ("api", "a"),
            ("pipeline", "c"),
            ("lava-callback", "d"),
        ):
            with self.subTest(tag=tag):
                key = tag.removeprefix("lava-") + "_digest"
                self.assertEqual(actual[key], "sha256:" + digit * 64)
                self.assertEqual(
                    self.matrix["outputs"][key],
                    "${{ steps.publish.outputs." + key + " }}",
                )
                self.assertEqual(
                    outputs[key]["value"],
                    "${{ jobs.build.outputs." + key + " }}",
                )
                variable = tag.upper().replace("-", "_") + "_IMAGE_DIGEST"
                self.assertEqual(
                    env[variable],
                    "${{ needs.call-docker-build.outputs." + key + " }}",
                )

    def test_missing_malformed_and_ambiguous_digests_stop_publication(self):
        """Reject a missing, malformed or ambiguous Docker Hub digest."""
        plans, _ = self.render()
        hub = "kernelci/kernelci@"
        for digests in (
            "ghcr.io/" + hub + DIGEST,
            hub + "latest",
            (hub + DIGEST + "\n") * 2,
        ):
            with self.subTest(digests=digests):
                result, output, _ = self.run_publish(
                    plans / "kernelci", digests
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(output, "")

    def test_push_retries_then_stops_on_registry_failure(self):
        """Give up after the same three attempts as kci docker build."""
        plans, _ = self.render()
        directory = plans / "kernelci"
        name = "ghcr.io/kernelci/kernelci"
        result, output, pushed = self.run_publish(directory, fail=name)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(pushed, [name] * 3)
        self.assertEqual(
            (directory / "delays").read_text().splitlines(), ["5", "10"]
        )
        self.assertEqual(output, "")
