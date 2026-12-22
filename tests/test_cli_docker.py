# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests for the ``kci docker`` command group."""

from unittest import mock

import click
import docker
import pytest
from click.testing import CliRunner

from kernelci.cli import kci
from kernelci.cli.docker import _do_push
from kernelci.docker import Docker


def test_grouped_toolchains_install_core_once_before_the_cross_compiler():
    """Share Core in groups and preserve cache order for single builds."""
    image = Docker("gcc-16", ["kselftest", "kernelci"], "arm64", None, None)
    cross = "gcc-16-aarch64-linux-gnu"
    install = "RUN git clone --depth=1 $core_url"
    local = image.get_dockerfile()
    grouped = image.get_dockerfile(grouped=True)
    assert local.index(cross) < local.index(install)
    assert grouped.count(install) == 1
    assert grouped.index(install) < grouped.index(cross)
    assert grouped.index(cross) < grouped.index("USER kernelci")
    assert grouped.endswith("WORKDIR /home/kernelci")
    plain = Docker("gcc-16", [], "arm64", None, None)
    assert install not in plain.get_dockerfile(grouped=True)


def test_api_uses_existing_core_or_installs_it_standalone():
    """Keep the API fragment usable without the Python KernelCI base."""
    for image in ("kernelci", "buildroot"):
        recipe = Docker(image, ["api"], None, None, None).get_dockerfile()
        assert recipe.count("RUN git clone --depth=1 $core_url") == 1
        assert recipe.count("RUN git clone --depth=1 $api_url") == 1
        assert "ENV KCI_VER_API=$api_rev" in recipe


@pytest.mark.parametrize(
    "config, message",
    [
        ("../escape: [{image: qemu}]", "../escape"),
        (
            "other: [{image: qemu, group_without_compilers: ../escape}]",
            "group_without_compilers",
        ),
        ("empty: []", "Empty Docker build group"),
        ("other: [{image: qemu}]", "Duplicate Docker image"),
        ("typo: [{image: kernelci, arch: [arm]}]", "typo.0.arch"),
        ("bad: [{image: gcc-16, arches: []}]", "bad.0.arches"),
        ("missing: [{image: unknown}]", "unknown.jinja2"),
    ],
)
def test_invalid_bake_groups_fail_before_build(tmp_path, config, message):
    """Reject invalid definitions before handing jobs to build runners."""
    path = tmp_path / "images.yaml"
    path.write_text(
        f"compiler:\n  first: [{{image: qemu}}]\nmisc:\n  {config}\n"
    )
    result = CliRunner().invoke(
        kci,
        [
            "docker",
            "generate-bake",
            "--config",
            str(path),
            str(tmp_path / "plans"),
        ],
    )
    assert result.exit_code == 1
    assert message in result.output
    assert not (tmp_path / "escape").exists()


def test_push_retries_registry_error():
    """Retry a failure returned in the registry's push stream."""
    helper = mock.Mock()
    helper.push_image.side_effect = [
        [{"errorDetail": {"message": "unknown blob"}}],
        [{"status": "Pushed"}],
    ]

    with mock.patch("kernelci.cli.docker.time.sleep") as sleep:
        _do_push(helper, "ghcr.io/kernelci/clang-21", "x86", verbose=False)

    assert helper.push_image.call_count == 2
    sleep.assert_called_once_with(5)


def test_push_retries_docker_exception():
    """Retry temporary errors raised by the Docker client."""
    helper = mock.Mock()
    helper.push_image.side_effect = [
        docker.errors.APIError("temporary registry failure"),
        [{"status": "Pushed"}],
    ]

    with mock.patch("kernelci.cli.docker.time.sleep") as sleep:
        _do_push(helper, "ghcr.io/kernelci/clang-21", "x86", verbose=False)

    assert helper.push_image.call_count == 2
    sleep.assert_called_once_with(5)


def test_push_fails_after_three_attempts():
    """Report the registry error once the retry budget is exhausted."""
    helper = mock.Mock()
    helper.push_image.return_value = [
        {"errorDetail": {"message": "unknown blob"}}
    ]

    with mock.patch("kernelci.cli.docker.time.sleep") as sleep:
        with pytest.raises(click.ClickException, match="unknown blob"):
            _do_push(
                helper,
                "ghcr.io/kernelci/clang-21",
                "x86",
                verbose=False,
            )

    assert helper.push_image.call_count == 3
    assert sleep.call_args_list == [mock.call(5), mock.call(10)]
