# SPDX-License-Identifier: LGPL-2.1-or-later
#
# Copyright (C) 2019 Linaro Limited
# Author: Dan Rue <dan.rue@linaro.org>
#
# Copyright (C) 2019, 2021, 2023 Collabora Limited
# Author: Guillaume Tucker <guillaume.tucker@collabora.com>

"""Unit test for KernelCI Runtime implementation"""

import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
import yaml
from jinja2 import Environment
from jinja2.exceptions import TemplateRuntimeError

import kernelci.config
import kernelci.legacy.lava
import kernelci.runtime
import kernelci.runtime.lava
from kernelci.config.platform import Platform
from kernelci.runtime.pull_labs import compute_tuxrun_parameters


def test_kci_raise_uses_jinja_runtime_error():
    """The runtime helper raises a template-specific exception."""
    kci_raise = kernelci.runtime.Runtime._get_jinja2_functions()["kci_raise"]

    with pytest.raises(TemplateRuntimeError, match="invalid parameters"):
        kci_raise("invalid parameters")


def test_legacy_kci_raise_uses_jinja_runtime_error():
    """The legacy LAVA helper raises a template-specific exception."""
    environment = Environment()
    kernelci.legacy.lava.add_kci_raise(environment)

    with pytest.raises(TemplateRuntimeError, match="invalid parameters"):
        environment.globals["kci_raise"]("invalid parameters")


@pytest.mark.parametrize(
    "docker_image", [None, "example.com/lava/fastboot:latest"]
)
def test_fastboot_docker_image_is_optional(docker_image):
    """Fastboot actions use a container only when one is configured."""
    template_dir = Path(__file__).parents[1] / "config" / "runtime"
    template = kernelci.runtime.Runtime._get_jinja2_environment(
        [template_dir]
    ).get_template("boot/fastboot.jinja2")
    params = {
        "boot_commands": "ramdisk",
        "device_dtb": "dtbs/qcom/apq8096-db820c.dtb",
        "fastboot_docker_image": docker_image,
        "node": {
            "artifacts": {
                "dtb": "https://example.com/apq8096-db820c.dtb",
                "kernel": "https://example.com/Image",
                "kselftest_tar_xz": "https://example.com/kselftest.tar.xz",
                "modules": "https://example.com/modules.tar.xz",
            },
            "data": {"kernel_type": "image"},
        },
        "ramdiskroot": "https://example.com/rootfs",
    }

    actions = yaml.safe_load(template.render(params))
    fastboot_deploy = actions[1]["deploy"]
    fastboot_boot = actions[2]["boot"]

    if docker_image:
        assert fastboot_deploy["to"] == "fastboot"
        assert fastboot_deploy["docker"] == {"image": docker_image}
        assert fastboot_boot["docker"] == {"image": docker_image}
    else:
        assert fastboot_deploy["to"] == "download"
        assert "docker" not in fastboot_deploy
        assert "docker" not in fastboot_boot


@pytest.mark.parametrize(
    ("rootfs_ref", "ramdisk_url"),
    [
        (
            "buildroot-baseline",
            "https://storage.kernelci.org/images/rootfs/buildroot/"
            "buildroot-baseline/20260915.0/{brarch}/rootfs.cpio.gz",
        ),
        (
            "bookworm-kselftest",
            "https://storage.kernelci.org/images/rootfs/debian/"
            "bookworm-kselftest/20250724.0/{brarch}/initrd.cpio.gz",
        ),
    ],
)
def test_efi_uses_configured_ramdisk(rootfs_ref, ramdisk_url):
    """EFI postprocessing uses the basename of the configured download."""
    template_dir = Path(__file__).parents[1] / "config" / "runtime"
    template = kernelci.runtime.Runtime._get_jinja2_environment(
        [template_dir]
    ).get_template("boot/efi.jinja2")
    platform = Platform(
        "qcs615-ride",
        arch="arm64",
        boot_method="efi",
        flash_image="https://example.com/flash.tar.gz",
    )
    params = {
        "rootfs_ref": rootfs_ref,
        "brarch": "arm64",
        "platform_config": platform,
        "device_dtb": "dtbs/qcom/qcs615-ride.dtb",
        "node": {
            "artifacts": {
                "dtb": "https://example.com/qcs615-ride.dtb",
                "kernel": "https://example.com/Image",
                "modules": "https://example.com/modules.tar.xz",
            },
            "data": {"kernel_type": "image"},
        },
    }
    kernelci.config.resolve_rootfs_params(
        params, {rootfs_ref: {"ramdisk": ramdisk_url}}
    )
    params = platform.format_params(params)

    deploy = yaml.safe_load(template.render(params))[0]["deploy"]
    download_url = deploy["images"]["ramdisk"]["url"]
    assert download_url == ramdisk_url.format(brarch="arm64")
    download_name = Path(urlsplit(download_url).path).name
    steps = deploy["postprocess"]["docker"]["steps"]
    assert any(
        step.split()[:4]
        == ["generate_boot_bins.sh", "efi", "--ramdisk", download_name]
        for step in steps
    )


class _FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        """Initialize a fake response with payload and status."""
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        """Raise an error when the response indicates failure."""
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        """Return the preloaded JSON payload."""
        return self._payload


class _FakeSession:
    def __init__(self, get_handler=None, post_handler=None):
        """Initialize a fake session with optional handlers."""
        self._get_handler = get_handler
        self._post_handler = post_handler
        self.calls = []

    def get(self, url, params=None, timeout=30):
        """Invoke the GET handler and return a fake response."""
        if not self._get_handler:
            raise AssertionError("GET handler not set")
        self.calls.append((url, params))
        return _FakeResponse(self._get_handler(url, params))

    def post(self, url, json=None, allow_redirects=False, timeout=30):
        """Invoke the POST handler and return its response."""
        if not self._post_handler:
            raise AssertionError("POST handler not set")
        self.calls.append((url, json))
        return self._post_handler(url, json)


def _lava_callback(lava_results):
    return kernelci.runtime.lava.Callback(
        {
            "status": kernelci.runtime.lava.Callback.INCOMPLETE,
            "definition": yaml.safe_dump({"metadata": {}}),
            "results": {"lava": yaml.safe_dump(lava_results)},
        }
    )


def _lava_job_node():
    return {
        "id": "lava-job-node",
        "name": "baseline",
        "result": "incomplete",
        "data": {},
    }


def test_lava_callback_early_infrastructure_failure_has_no_setup():
    """Early infrastructure errors should not invent a setup test suite."""
    callback = _lava_callback(
        [
            {
                "name": "job",
                "result": "fail",
                "metadata": {
                    "error_type": "Infrastructure",
                    "error_msg": "Deployment failed before boot actions",
                },
            }
        ]
    )

    results = callback.get_results()
    hierarchy = callback.get_hierarchy(results, _lava_job_node())

    assert results == {}
    assert hierarchy["node"]["result"] == "incomplete"
    assert hierarchy["node"]["data"]["error_code"] == "Infrastructure"
    assert hierarchy["child_nodes"] == []


@pytest.mark.parametrize(
    ("lava_test", "setup_result"),
    [
        ({"name": "login-action", "result": "fail"}, {"login": "fail"}),
        (
            {"name": "kernel-messages", "result": "fail"},
            {"kernelmsg": "fail"},
        ),
    ],
)
def test_lava_callback_infrastructure_setup_failures_stay_incomplete(
    lava_test, setup_result
):
    """Infrastructure errors should remain incomplete even with setup failures."""
    callback = _lava_callback(
        [
            {
                "name": "job",
                "result": "fail",
                "metadata": {
                    "error_type": "Infrastructure",
                    "error_msg": "LAVA setup failed",
                },
            },
            {"name": "1_setup", "result": "fail", "metadata": {}},
            {**lava_test, "metadata": {}},
        ]
    )

    results = callback.get_results()
    hierarchy = callback.get_hierarchy(results, _lava_job_node())

    assert results == {"setup": setup_result}
    assert hierarchy["node"]["result"] == "incomplete"
    assert hierarchy["node"]["data"]["error_code"] == "Infrastructure"
    assert hierarchy["child_nodes"][0]["node"]["result"] == "fail"


def test_runtimes_init():
    """Test that all the runtimes can be initialised (offline)"""
    config = kernelci.config.load("tests/configs/runtimes.yaml")
    runtimes = config["runtimes"]
    for runtime_name, runtime_config in runtimes.items():
        print(f"Runtime name: {runtime_name}")
        kernelci.runtime.get_runtime(runtime_config)


def test_lava_priority_hierarchy():
    """Test LAVA priority: human=highest, tree=high/medium/low"""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtimes = config["runtimes"]
    runtime_config = runtimes["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)

    job_config_no_priority = type("JobConfig", (), {"priority": None})()

    job_human_high_tree = type(
        "Job",
        (),
        {
            "node": {
                "data": {"tree_priority": "high"},
                "submitter": "user@example.com",
            },
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 80 / 100)
    assert lab._get_priority(job_human_high_tree) == expected_priority

    job_pipeline_high_tree = type(
        "Job",
        (),
        {
            "node": {
                "data": {"tree_priority": "high"},
                "submitter": "service:pipeline",
            },
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 60 / 100)
    assert lab._get_priority(job_pipeline_high_tree) == expected_priority

    job_medium_tree = type(
        "Job",
        (),
        {
            "node": {
                "data": {"tree_priority": "medium"},
                "submitter": "service:pipeline",
            },
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 40 / 100)
    assert lab._get_priority(job_medium_tree) == expected_priority

    job_low_tree = type(
        "Job",
        (),
        {
            "node": {
                "data": {"tree_priority": "low"},
                "submitter": "service:pipeline",
            },
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 20 / 100)
    assert lab._get_priority(job_low_tree) == expected_priority

    job_default = type(
        "Job",
        (),
        {
            "node": {"data": {}, "submitter": "service:pipeline"},
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 20 / 100)
    assert lab._get_priority(job_default) == expected_priority

    # Human submission with user-specified string priority
    job_human_set_high = type(
        "Job",
        (),
        {
            "node": {
                "data": {"priority": "high"},
                "submitter": "user@example.com",
            },
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 60 / 100)
    assert lab._get_priority(job_human_set_high) == expected_priority

    # Human submission with user-specified numeric priority
    job_human_set_numeric = type(
        "Job",
        (),
        {
            "node": {"data": {"priority": 50}, "submitter": "user@example.com"},
            "config": job_config_no_priority,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 50 / 100)
    assert lab._get_priority(job_human_set_numeric) == expected_priority


def test_lava_priority_job_config_fallback():
    """Test priority fallback to job.config.priority with string values"""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtimes = config["runtimes"]
    runtime_config = runtimes["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)

    job_config_medium = type("JobConfig", (), {"priority": "medium"})()
    job_fallback_str = type(
        "Job",
        (),
        {
            "node": {"data": {}, "submitter": "service:pipeline"},
            "config": job_config_medium,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 40 / 100)
    assert lab._get_priority(job_fallback_str) == expected_priority

    job_config_high = type("JobConfig", (), {"priority": "high"})()
    job_fallback_high = type(
        "Job",
        (),
        {
            "node": {"data": {}, "submitter": "service:pipeline"},
            "config": job_config_high,
        },
    )()
    expected_priority = int(12 + (40 - 12) * 60 / 100)
    assert lab._get_priority(job_fallback_high) == expected_priority


def test_lava_priority_scale():
    """Test the logic for determining the priority of LAVA jobs"""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtimes = config["runtimes"]
    plans = config["test_plans"]

    prio_specs = {
        "lab-baylibre": {
            "baseline": 90,
            "baseline-nfs": 85,
        },
        "lab-broonie": {
            "baseline": 40 * 90 / 100,
            "baseline-nfs": 40 * 85 / 100,
        },
        "lab-collabora-staging": {
            "baseline": 45 * 90 / 100,
            "baseline-nfs": 45 * 85 / 100,
        },
        "lab-min-12-max-40": {
            "baseline": 12 + (40 - 12) * 90 / 100,
            "baseline-nfs": 12 + (40 - 12) * 85 / 100,
        },
    }

    for runtime_name, specs in prio_specs.items():
        runtime_config = runtimes[runtime_name]
        priorities = " ".join(
            str(prio)
            for prio in [
                runtime_config.priority,
                runtime_config.priority_min,
                runtime_config.priority_max,
            ]
        )
        print(f"{runtime_name}: {priorities}")
        lab = kernelci.runtime.get_runtime(runtime_config)
        lab.import_devices(f"tests/configs/{runtime_name}.json")
        for plan_name, priority in specs.items():
            plan_config = plans[plan_name]
            lab_priority = lab._get_priority(plan_config)
            spec_priority = int(priority)
            print(f"* {plan_name:12s} {lab_priority:3d} {spec_priority:3d}")
            assert lab_priority == spec_priority


def test_lava_get_devicetype_job_count():
    """Test queued job count via jobs API with state=Submitted."""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtime_config = config["runtimes"]["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)

    def handler(url, params):
        assert url.endswith("jobs/")
        assert params.get("state") == "Submitted"
        dev_type = params.get("requested_device_type")
        if dev_type == "type-a":
            return {"count": 61, "next": None, "previous": None, "results": []}
        if dev_type == "type-b":
            return {"count": 40, "next": None, "previous": None, "results": []}
        raise AssertionError(f"Unexpected request: {url} {params}")

    lab._server = types.SimpleNamespace(
        url="http://lava/api/v0.2/",
        session=_FakeSession(get_handler=handler),
    )

    counts = lab.get_devicetype_job_count(["type-a", "type-b"])
    assert counts == {"type-a": 61, "type-b": 40}


def test_lava_get_device_names_by_type():
    """Test device name lookups with type filtering and health checks."""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtime_config = config["runtimes"]["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)

    def handler(url, params):
        if url.endswith("devices/"):
            dev_type = params.get("device_type")
            if dev_type == "type-a":
                return {
                    "results": [
                        {
                            "device_type": "type-a",
                            "hostname": "dev-1",
                            "health": "Good",
                        },
                        {
                            "device_type": "type-a",
                            "hostname": "dev-2",
                            "health": "Bad",
                        },
                        {
                            "device_type": "type-b",
                            "hostname": "dev-x",
                            "health": "Good",
                        },
                    ],
                    "next": None,
                }
            if dev_type == "type-b":
                return {
                    "results": [
                        {
                            "device_type": "type-b",
                            "hostname": "dev-3",
                            "health": "Good",
                        },
                    ],
                    "next": None,
                }
        raise AssertionError(f"Unexpected request: {url} {params}")

    lab._server = types.SimpleNamespace(
        url="http://lava/api/v0.2/",
        session=_FakeSession(get_handler=handler),
    )

    names = lab.get_device_names_by_type("type-a", online_only=True)
    assert names == ["dev-1"]

    names_by_type = lab.get_device_names_by_type(["type-a", "type-b"])
    assert names_by_type == {"type-a": ["dev-1", "dev-2"], "type-b": ["dev-3"]}


def test_lava_submit_rest():
    """Test LAVA REST submission builds a job with expected payload."""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtime_config = config["runtimes"]["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)

    captured = {}

    def post_handler(url, payload):
        assert url.endswith("jobs/")
        captured["json"] = payload
        return _FakeResponse({"job_ids": [123]})

    lab._server = types.SimpleNamespace(
        url="http://lava/api/v0.2/",
        session=_FakeSession(post_handler=post_handler),
    )

    job_id = lab._submit("jobdef")
    assert job_id == 123
    assert captured["json"]["definition"] == "jobdef"


def _node_with_branch(branch):
    return {"data": {"kernel_revision": {"branch": branch}}}


def test_compute_tuxrun_parameters_legacy_fvp():
    """Old stable trees on FVP clamp to an older Arm arch version."""
    for branch in ("linux-5.15.y", "linux-6.1.y"):
        params = compute_tuxrun_parameters(
            "fvp-aemva", _node_with_branch(branch)
        )
        assert params == {"FVP_ARM_ARCH_VERSION": "9.5"}


def test_compute_tuxrun_parameters_modern_fvp():
    """Mainline and modern stable trees on FVP keep the default arch version."""
    for branch in ("master", "linux-6.6.y", "linux-6.12.y", "linux-next"):
        params = compute_tuxrun_parameters(
            "fvp-aemva", _node_with_branch(branch)
        )
        assert params == {}


def test_compute_tuxrun_parameters_non_fvp():
    """Non-FVP platforms get no tuxrun parameters regardless of branch."""
    for platform in ("qemu-arm64", "rpi4", "rk3588"):
        params = compute_tuxrun_parameters(
            platform, _node_with_branch("linux-5.15.y")
        )
        assert params == {}


def test_compute_tuxrun_parameters_missing_branch():
    """Nodes lacking kernel_revision.branch get an empty parameter set."""
    assert compute_tuxrun_parameters("fvp-aemva", {}) == {}
    assert compute_tuxrun_parameters("fvp-aemva", {"data": {}}) == {}


class _LivenessSession:
    """Session recording the liveness request and replaying a canned answer"""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, timeout))
        if self.error:
            raise self.error
        return self.response


def _liveness_lab(response=None, error=None):
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtime_config = config["runtimes"]["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)
    lab._server = types.SimpleNamespace(
        url="http://lava/api/v0.2/",
        session=_LivenessSession(response=response, error=error),
    )
    return lab


def test_lava_is_alive_reports_the_version():
    """A 200 from /system/version/ means the lab is up."""
    lab = _liveness_lab(_FakeResponse({"version": "2026.07"}))

    alive, detail = lab.is_alive()

    assert alive is True
    assert "2026.07" in detail
    url, timeout = lab._server.session.calls[0]
    assert url == "http://lava/api/v0.2/system/version/"
    # Connect fast, then allow the probe timeout for the answer.
    assert timeout == (
        kernelci.runtime.lava.LAVA.CONNECT_TIMEOUT,
        kernelci.runtime.lava.LAVA.LIVENESS_TIMEOUT,
    )


def test_lava_is_alive_treats_forbidden_as_reachable():
    """A lab that refuses the request has still answered it."""
    lab = _liveness_lab(_FakeResponse({}, status_code=403))

    alive, detail = lab.is_alive()

    assert alive is True
    assert "403" in detail


def test_lava_is_alive_reports_server_errors_as_down():
    """A 5xx means the instance cannot serve requests."""
    lab = _liveness_lab(_FakeResponse({}, status_code=502))

    alive, detail = lab.is_alive()

    assert alive is False
    assert "502" in detail


def test_lava_is_alive_reports_transport_failures_as_down():
    """An unreachable host is the case this probe exists for."""
    lab = _liveness_lab(
        error=requests.ConnectionError("Network is unreachable")
    )

    alive, detail = lab.is_alive()

    assert alive is False
    assert "Network is unreachable" in detail


def test_lava_is_alive_without_server_url():
    """A runtime storing jobs externally has no server to probe."""
    config = kernelci.config.load("tests/configs/lava-runtimes.yaml")
    runtime_config = config["runtimes"]["lab-min-12-max-40-new-runtime"]
    lab = kernelci.runtime.get_runtime(runtime_config)
    lab._server = types.SimpleNamespace(url=None, session=None)

    assert lab.is_alive() == (True, "no server URL configured")
