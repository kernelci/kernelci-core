# SPDX-License-Identifier: LGPL-2.1-or-later
"""Tests for kernelci.kbuild build script generation and metadata"""

import json
import os
import socket
import subprocess
import sys
import types
import unittest.mock

import pytest
import requests

import kernelci.kbuild
from kernelci.kbuild import KBuild


def _kbuild(tmp_path, compiler="clang-21", arch="x86_64"):
    kbuild = object.__new__(KBuild)
    kbuild._af_dir = str(tmp_path / "artifacts")
    kbuild._workspace = str(tmp_path)
    kbuild._srcdir = str(tmp_path / "linux")
    kbuild._arch = arch
    kbuild._compiler = compiler
    kbuild._defconfig = "defconfig"
    kbuild._fragments = []
    kbuild._kconfig_adds = []
    kbuild._config_full = ""
    kbuild._backend = "tuxmake"
    kbuild._dtbs_check = True
    kbuild._kselftest = False
    kbuild._steps = []
    kbuild._artifacts = []
    kbuild._current_job = None
    os.makedirs(kbuild._af_dir)
    return kbuild


def _fake_tuxmake(monkeypatch, compiler_bin):
    fake_pkg = types.ModuleType("tuxmake")
    fake_arch = types.ModuleType("tuxmake.arch")
    fake_toolchain = types.ModuleType("tuxmake.toolchain")

    class Architecture:
        def __init__(self, name):
            self.name = name

    class Toolchain:
        def __init__(self, name):
            self.name = name

        def compiler(self, arch):
            return compiler_bin

    fake_arch.Architecture = Architecture
    fake_toolchain.Toolchain = Toolchain
    monkeypatch.setitem(sys.modules, "tuxmake", fake_pkg)
    monkeypatch.setitem(sys.modules, "tuxmake.arch", fake_arch)
    monkeypatch.setitem(sys.modules, "tuxmake.toolchain", fake_toolchain)


class TestCompilerVersionProbe:
    def test_probe_before_build(self, tmp_path, monkeypatch):
        _fake_tuxmake(monkeypatch, "clang")
        kbuild = _kbuild(tmp_path)
        kbuild._build_with_tuxmake()
        steps = kbuild._steps
        probe = steps.index("clang --version || true")
        build = next(
            i for i, s in enumerate(steps) if "tuxmake --runtime=null" in s
        )
        assert probe < build

    def test_probe_uses_tuxmake_resolution(self, tmp_path, monkeypatch):
        _fake_tuxmake(monkeypatch, "aarch64-linux-gnu-gcc")
        kbuild = _kbuild(tmp_path, compiler="gcc-14", arch="arm64")
        kbuild._build_with_tuxmake()
        assert "aarch64-linux-gnu-gcc --version || true" in kbuild._steps

    def test_probe_clang_fallback_without_tuxmake(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "tuxmake", None)
        kbuild = _kbuild(tmp_path, compiler="clang-21")
        kbuild._build_with_tuxmake()
        assert "clang --version || true" in kbuild._steps

    def test_no_probe_for_gcc_without_tuxmake(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "tuxmake", None)
        kbuild = _kbuild(tmp_path, compiler="gcc-14")
        kbuild._build_with_tuxmake()
        assert not any("--version" in s for s in kbuild._steps)


@pytest.mark.parametrize("has_runtime", [True, False])
def test_perf_runtime_files(tmp_path, monkeypatch, has_runtime):
    kbuild = _kbuild(tmp_path)
    runtime = tmp_path / "runtime files"
    install_dir = tmp_path / "build files/perf-install"
    install_dir.mkdir(parents=True)
    stale = install_dir / "old-library.so"
    stale.touch()
    if has_runtime:
        library_dir = runtime / "usr/lib/aarch64-linux-gnu"
        library_dir.mkdir(parents=True)
        (library_dir / "libopencsd.so.1.8.3").write_bytes(b"OpenCSD")
        (library_dir / "libopencsd.so.1").symlink_to("libopencsd.so.1.8.3")
    monkeypatch.setattr(kernelci.kbuild, "PERF_RUNTIME_DIR", str(runtime))
    kbuild._stage_perf_runtime(str(install_dir.parent))

    subprocess.run(["bash", "-e", "-c", "\n".join(kbuild._steps)], check=True)

    assert not stale.exists()
    if has_runtime:
        link = install_dir / "usr/lib/aarch64-linux-gnu/libopencsd.so.1"
        assert link.is_symlink()
        assert link.read_bytes() == b"OpenCSD"
    else:
        assert not install_dir.exists()


class TestFragments:
    @staticmethod
    def _fragments(tmp_path, fragments, fragment_configs):
        kbuild = _kbuild(tmp_path)
        kbuild._fragments = fragments
        kbuild._fragment_configs = fragment_configs
        kbuild._fragments_dir = os.path.join(kbuild._af_dir, "fragments")
        os.makedirs(kbuild._fragments_dir)
        return kbuild

    def test_make_target_is_not_written_to_a_fragment_file(self, tmp_path):
        kbuild = self._fragments(
            tmp_path,
            ["kselftest"],
            {"kselftest": {"configs": ["make:kselftest-merge"]}},
        )

        kconfig_adds = kbuild._parse_fragments()

        # kconfig would merge the directive as "unexpected data"
        assert kconfig_adds == ["make:kselftest-merge"]
        assert os.listdir(kbuild._fragments_dir) == []
        assert kbuild._artifacts == []
        assert kbuild._config_full == "+kselftest"

    def test_make_targets_are_split_from_config_symbols(self, tmp_path):
        kbuild = self._fragments(
            tmp_path,
            ["kselftest"],
            {
                "kselftest": {
                    "configs": [
                        "make:kselftest-merge",
                        "CONFIG_KUNIT=y",
                    ]
                }
            },
        )

        kconfig_adds = kbuild._parse_fragments()

        fragfile = os.path.join(kbuild._fragments_dir, "0.config")
        assert kconfig_adds == ["make:kselftest-merge", fragfile]
        with open(fragfile) as f:
            assert f.read() == "CONFIG_KUNIT=y\n"

    def test_make_target_is_passed_to_tuxmake(self, tmp_path):
        kbuild = _kbuild(tmp_path)
        kbuild._kconfig_adds = ["make:kselftest-merge"]

        parts = kbuild._tuxmake_base(kbuild._af_dir, "defconfig", [])

        assert "--kconfig-add=make:kselftest-merge" in parts

    def test_make_target_is_run_by_the_make_backend(self, tmp_path):
        kbuild = _kbuild(tmp_path)
        kbuild._backend = "make"
        fragfile = os.path.join(kbuild._af_dir, "0.config")

        kbuild._merge_frags(["make:kselftest-merge", fragfile])

        steps = kbuild._steps
        merge = steps.index("make kselftest-merge")
        assert (
            steps.index(
                f"./scripts/kconfig/merge_config.sh -m .config {fragfile}"
            )
            > merge
        )
        # kselftest-merge needs a .config to merge into
        assert steps.index("make defconfig") < merge

    @pytest.mark.parametrize(
        "target", ["kselftest-merge", "kvm_guest.config", "64bit.config"]
    )
    def test_make_target_name_is_accepted(self, tmp_path, target):
        kbuild = self._fragments(
            tmp_path, ["frag"], {"frag": {"configs": [f"make:{target}"]}}
        )

        assert kbuild._parse_fragments() == [f"make:{target}"]

    def test_bare_make_directive_is_skipped(self, tmp_path):
        kbuild = self._fragments(
            tmp_path, ["frag"], {"frag": {"configs": ["make:"]}}
        )

        assert kbuild._parse_fragments() == []

    @pytest.mark.parametrize(
        "target",
        [
            "x; rm -rf /",
            "$(id)",
            "`id`",
            "a b",
            "x|y",
            "-j99",
            "V=1",
            "generic/32r2.config",
        ],
    )
    def test_make_target_that_is_not_a_name_is_refused(self, tmp_path, target):
        kbuild = self._fragments(
            tmp_path, ["frag"], {"frag": {"configs": [f"make:{target}"]}}
        )
        failures = []
        kbuild.submit_failure = failures.append

        with pytest.raises(SystemExit):
            kbuild._parse_fragments()

        assert failures

    def test_tree_file_is_not_written_to_a_fragment_file(self, tmp_path):
        kbuild = self._fragments(
            tmp_path,
            ["kselftest-arm64"],
            {
                "kselftest-arm64": {
                    "configs": ["tree:tools/testing/selftests/arm64/config"]
                }
            },
        )

        kconfig_adds = kbuild._parse_fragments()

        assert kconfig_adds == ["tree:tools/testing/selftests/arm64/config"]
        assert os.listdir(kbuild._fragments_dir) == []
        assert kbuild._artifacts == []
        assert kbuild._config_full == "+kselftest-arm64"

    def test_tree_files_are_split_from_config_symbols(self, tmp_path):
        kbuild = self._fragments(
            tmp_path,
            ["kselftest-arm64"],
            {
                "kselftest-arm64": {
                    "configs": [
                        "tree:tools/testing/selftests/arm64/config",
                        "CONFIG_KUNIT=y",
                    ]
                }
            },
        )

        kconfig_adds = kbuild._parse_fragments()

        fragfile = os.path.join(kbuild._fragments_dir, "0.config")
        assert kconfig_adds == [
            "tree:tools/testing/selftests/arm64/config",
            fragfile,
        ]
        with open(fragfile) as f:
            assert f.read() == "CONFIG_KUNIT=y\n"

    def test_entries_are_merged_in_the_order_written(self, tmp_path):
        perf = "tools/perf/tests/config-fragments"
        kbuild = self._fragments(
            tmp_path,
            ["perf-arm64"],
            {
                "perf-arm64": {
                    "configs": [
                        "CONFIG_A=y",
                        f"tree:{perf}/config",
                        "CONFIG_TRACING=n",
                        "CONFIG_B=y",
                        f"tree:{perf}/arm64",
                    ]
                }
            },
        )

        kconfig_adds = kbuild._parse_fragments()

        first = os.path.join(kbuild._fragments_dir, "0.config")
        second = os.path.join(kbuild._fragments_dir, "0.1.config")
        assert kconfig_adds == [
            first,
            f"tree:{perf}/config",
            second,
            f"tree:{perf}/arm64",
        ]
        with open(first) as f:
            assert f.read() == "CONFIG_A=y\n"
        with open(second) as f:
            assert f.read() == "CONFIG_TRACING=n\nCONFIG_B=y\n"
        assert kbuild._artifacts == [
            "fragments/0.config",
            "fragments/0.1.config",
        ]

        kbuild._merge_frags(kconfig_adds)
        merged = [
            s.split()[-1] if s.startswith("./") else s.split()[3]
            for s in kbuild._steps
            if "merge_config.sh" in s
        ]
        assert merged == [first, f"{perf}/config", second, f"{perf}/arm64"]

        kbuild._kconfig_adds = kconfig_adds
        parts = kbuild._tuxmake_base(kbuild._af_dir, "defconfig", [])
        added = [
            p.split()[3] if p.startswith("$(") else p.split("=", 1)[1]
            for p in parts
            if p.startswith(("$(", "--kconfig-add="))
        ]
        assert added == [
            first,
            os.path.join(kbuild._srcdir, perf, "config"),
            second,
            os.path.join(kbuild._srcdir, perf, "arm64"),
        ]

    def test_tree_files_are_merged_in_order(self, tmp_path):
        perf = "tools/perf/tests/config-fragments"
        kbuild = self._fragments(
            tmp_path,
            ["perf-arm64"],
            {
                "perf-arm64": {
                    "configs": [f"tree:{perf}/config", f"tree:{perf}/arm64"]
                }
            },
        )

        kconfig_adds = kbuild._parse_fragments()

        assert kconfig_adds == [f"tree:{perf}/config", f"tree:{perf}/arm64"]
        kbuild._merge_frags(kconfig_adds)
        merges = [s for s in kbuild._steps if "merge_config.sh" in s]
        assert [m.split()[3] for m in merges] == [
            f"{perf}/config",
            f"{perf}/arm64",
        ]
        kbuild._kconfig_adds = kconfig_adds
        parts = kbuild._tuxmake_base(kbuild._af_dir, "defconfig", [])
        added = [p for p in parts if perf in p]
        assert [
            os.path.relpath(p.split()[3], kbuild._srcdir) for p in added
        ] == [
            f"{perf}/config",
            f"{perf}/arm64",
        ]

    @pytest.mark.parametrize(
        "path",
        [
            "./",
            "x/..",
            "../outside.config",
            "/etc/passwd",
            "tools/../../x",
            "",
            "tools/x; rm -rf /",
            "tools/$(id)",
            "tools/`id`",
            "tools/a b",
            "tools/x|y",
            ".",
            "tools/..",
        ],
    )
    def test_tree_file_outside_the_tree_is_refused(self, tmp_path, path):
        kbuild = self._fragments(
            tmp_path,
            ["bad"],
            {"bad": {"configs": [f"tree:{path}"]}},
        )
        failures = []
        kbuild.submit_failure = failures.append

        with pytest.raises(SystemExit):
            kbuild._parse_fragments()

        assert failures

    def test_tree_file_is_merged_by_the_make_backend(self, tmp_path):
        kbuild = _kbuild(tmp_path)
        kbuild._backend = "make"

        kbuild._merge_frags(["tree:tools/testing/selftests/arm64/config"])

        steps = kbuild._steps
        merge = next(
            i
            for i, s in enumerate(steps)
            if "merge_config.sh -m .config tools/testing/selftests/arm64/config"
            in s
        )
        assert steps.index(f"cd {kbuild._srcdir}") < merge
        assert steps.index("make defconfig") < merge

    @pytest.mark.parametrize("present", [True, False])
    def test_make_backend_merges_a_tree_file_only_when_present(
        self, tmp_path, present
    ):
        kbuild = _kbuild(tmp_path)
        kbuild._backend = "make"
        kbuild._merge_frags(["tree:tools/testing/selftests/arm64/config"])
        merge = next(s for s in kbuild._steps if "merge_config.sh" in s)
        src = tmp_path / "linux"
        (src / "tools/testing/selftests/arm64").mkdir(parents=True)
        if present:
            (src / "tools/testing/selftests/arm64/config").write_text(
                "CONFIG_X=y\n"
            )
        merge_config = src / "scripts/kconfig/merge_config.sh"
        merge_config.parent.mkdir(parents=True)
        merge_config.write_text('#!/bin/sh\necho "$@" > merged\n')
        merge_config.chmod(0o755)
        script = tmp_path / "merge.sh"
        script.write_text(f"set -eE -o pipefail\ncd {src}\n{merge}\n")

        result = subprocess.run(
            ["bash", str(script)], capture_output=True, text=True
        )

        assert result.returncode == 0
        merged = src / "merged"
        if present:
            assert merged.read_text().split() == [
                "-m",
                ".config",
                "tools/testing/selftests/arm64/config",
            ]
        else:
            assert not merged.exists()
            assert "not in this tree" in result.stdout

    def test_tree_file_is_passed_to_tuxmake_from_the_tree(self, tmp_path):
        kbuild = _kbuild(tmp_path)
        kbuild._kconfig_adds = ["tree:tools/testing/selftests/arm64/config"]

        parts = kbuild._tuxmake_base(kbuild._af_dir, "defconfig", [])

        path = os.path.join(
            kbuild._srcdir, "tools/testing/selftests/arm64/config"
        )
        assert not os.path.exists(path)
        added = [p for p in parts if path in p]
        assert len(added) == 1
        assert f"--kconfig-add={path}" in added[0]

    @pytest.mark.parametrize("present", [True, False])
    def test_tuxmake_adds_a_tree_file_only_when_present(
        self, tmp_path, present
    ):
        kbuild = _kbuild(tmp_path)
        kbuild._kconfig_adds = ["tree:tools/testing/selftests/arm64/config"]
        path = os.path.join(
            kbuild._srcdir, "tools/testing/selftests/arm64/config"
        )
        if present:
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write("CONFIG_X=y\n")
        parts = kbuild._tuxmake_base(kbuild._af_dir, "defconfig", [])
        added = next(p for p in parts if path in p)

        result = subprocess.run(
            [
                "bash",
                "-c",
                f"set -eE -o pipefail; set -- {added}; "
                'echo $#; for a; do echo "$a"; done',
            ],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        expected = [f"--kconfig-add={path}"] if present else []
        assert result.stdout.splitlines() == [str(len(expected))] + expected


class TestKselftestSuiteResults:
    def test_names_identify_build_results(self, tmp_path):
        kbuild = _kbuild(tmp_path)
        af_dir = tmp_path / "artifacts"
        (af_dir / "kselftest_targets.txt").write_text(
            "accel net/mptcp\n", encoding="utf-8"
        )
        (af_dir / "kselftest_metadata.json").write_text(
            json.dumps(
                {
                    "artifacts": {
                        "kselftest": [
                            "accel/test_accel",
                            "net/mptcp/mptcp_connect",
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            ("build.kselftest.net.mptcp", "pass"),
        ]


def _suite_artifacts(tmp_path, targets, files, records=None, version="1"):
    """Write the kselftest artifacts that _kselftest_suite_results() reads.

    'records' are (phase, name, status) tuples of the build report, or None
    for a kernel that does not write one. 'version' is the content of the
    report version file, or None to leave it out.
    """
    kbuild = _kbuild(tmp_path)
    af_dir = tmp_path / "artifacts"
    (af_dir / "kselftest_targets.txt").write_text(
        " ".join(targets) + "\n", encoding="utf-8"
    )
    (af_dir / "kselftest_metadata.json").write_text(
        json.dumps({"artifacts": {"kselftest": files}}), encoding="utf-8"
    )
    if version is not None:
        (af_dir / "kselftest_report_version.txt").write_text(
            version + "\n", encoding="utf-8"
        )
    lines = [f"{p}\t{n}\t{s}\n" for p, n, s in records or []]
    (af_dir / "build_kselftest_report.tsv").write_text(
        "".join(lines), encoding="utf-8"
    )
    return kbuild


class TestKselftestBuildReport:
    TARGETS = ["accel", "filesystems/configfs", "sparc64", "net", "net/mptcp"]
    FILES = [
        "./accel/test_accel",
        "./filesystems/configfs/settings",
        "./net/tcp_test",
        "./net/mptcp/mptcp_connect",
    ]

    def test_report_decides_suite_results(self, tmp_path):
        records = [
            ("all", "accel", 0),
            ("all", "filesystems/configfs", 2),
            ("all", "sparc64", 0),
            ("all", "net", 0),
            ("all", "net/mptcp", 0),
            ("install", "accel", 0),
            ("install", "filesystems/configfs", 0),
            ("install", "sparc64", 0),
            ("install", "net/lib", 2),
            ("install", "net", 0),
            ("install", "net/mptcp", 0),
        ]
        kbuild = _suite_artifacts(tmp_path, self.TARGETS, self.FILES, records)

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            # Installed a file although its build failed.
            ("build.kselftest.filesystems.configfs", "fail"),
            # Built and installed nothing on this architecture.
            ("build.kselftest.sparc64", "skip"),
            # The failed dependency counts for net, not net/mptcp.
            ("build.kselftest.net", "fail"),
            ("build.kselftest.net.mptcp", "pass"),
        ]

    def test_suite_without_records_fails(self, tmp_path):
        records = [("all", "accel", 0), ("install", "accel", 0)]
        kbuild = _suite_artifacts(
            tmp_path, ["accel", "net"], self.FILES, records
        )

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            ("build.kselftest.net", "fail"),
        ]

    @pytest.mark.parametrize(
        "version, x86_result", [("1", "skip"), ("", "pass")]
    )
    def test_nested_installed_files(self, tmp_path, version, x86_result):
        targets = ["x86", "x86/bugs", "arm64"]
        files = ["./x86/bugs/its_sysfs.py", "arm64/fp/fpmr"]
        records = [
            (phase, t, 0) for phase in ("all", "install") for t in targets
        ]
        kbuild = _suite_artifacts(tmp_path, targets, files, records, version)

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.x86", x86_result),
            ("build.kselftest.x86.bugs", "pass"),
            ("build.kselftest.arm64", "pass"),
        ]

    @pytest.mark.parametrize(
        "filename",
        ["build_kselftest_report.tsv", "kselftest_report_version.txt"],
    )
    def test_undecodable_report_uses_file_presence(self, tmp_path, filename):
        records = [("all", "accel", 2), ("all", "sparc64", 0)]
        kbuild = _suite_artifacts(
            tmp_path, ["accel", "sparc64"], self.FILES, records
        )
        (tmp_path / "artifacts" / filename).write_bytes(b"\xff")

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            ("build.kselftest.sparc64", "fail"),
        ]

    def test_subdirectory_records_count_for_suite(self, tmp_path):
        records = [
            ("all", "arm64", 0),
            ("all", "arm64/tags", 2),
            ("install", "arm64", 0),
        ]
        kbuild = _suite_artifacts(
            tmp_path, ["arm64"], ["arm64/fp/fpmr"], records
        )

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.arm64", "fail"),
        ]

    def test_malformed_and_unknown_records_are_ignored(self, tmp_path):
        records = [
            ("all", "accel", 0),
            ("all", "accel", "x"),
            ("build", "accel", 2),
            ("all", "acceleration", 2),
            ("install", "accel", 0),
        ]
        kbuild = _suite_artifacts(tmp_path, ["accel"], self.FILES, records)
        report = tmp_path / "artifacts" / "build_kselftest_report.tsv"
        with report.open("a", encoding="utf-8") as f:
            f.write("accel\t2\n")

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
        ]

    @pytest.mark.parametrize("version", [None, "", "2"])
    def test_installed_files_without_known_report(self, tmp_path, version):
        records = [("all", "filesystems/configfs", 2), ("all", "sparc64", 0)]
        kbuild = _suite_artifacts(
            tmp_path, self.TARGETS, self.FILES, records, version
        )

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            ("build.kselftest.filesystems.configfs", "pass"),
            ("build.kselftest.sparc64", "fail"),
            ("build.kselftest.net", "pass"),
            ("build.kselftest.net.mptcp", "pass"),
        ]

    def test_installed_files_with_empty_report(self, tmp_path):
        kbuild = _suite_artifacts(tmp_path, ["accel", "sparc64"], self.FILES)

        assert kbuild._kselftest_suite_results("pass") == [
            ("build.kselftest.accel", "pass"),
            ("build.kselftest.sparc64", "fail"),
        ]

    @pytest.mark.parametrize("kselftest_result", ["skip", "fail"])
    def test_report_does_not_change_aggregate_results(
        self, tmp_path, kselftest_result
    ):
        records = [("all", "accel", 0), ("install", "accel", 0)]
        kbuild = _suite_artifacts(tmp_path, ["accel"], self.FILES, records)

        assert kbuild._kselftest_suite_results(kselftest_result) == [
            ("build.kselftest.accel", kselftest_result),
        ]


def _tuxmake_invocations(
    tmp_path, monkeypatch, kselftest, dtbs_check=False, arch="x86_64"
):
    monkeypatch.setitem(sys.modules, "tuxmake", None)
    kbuild = _kbuild(tmp_path, arch=arch)
    kbuild._dtbs_check = dtbs_check
    kbuild._kselftest = kselftest
    kbuild._extra_targets = []
    kbuild._fetch_firmware = lambda: None
    kbuild._build_with_tuxmake()
    return [s for s in kbuild._steps if s.startswith("tuxmake --runtime=null")]


class TestKselftestBuildDir:
    def test_kselftest_builds_in_kept_kernel_tree(self, tmp_path, monkeypatch):
        kernel, kselftest = _tuxmake_invocations(tmp_path, monkeypatch, True)
        build_dir = f"{tmp_path}/kernel_build"

        assert f"--build-dir={build_dir}" in kernel.split()
        assert f"--output-dir={tmp_path}/artifacts" in kernel.split()
        assert f"--build-dir={build_dir}" in kselftest.split()
        assert f"--output-dir={tmp_path}/kselftest_build" in kselftest.split()

    def test_kselftest_records_build_report(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "tuxmake", None)
        kbuild = _kbuild(tmp_path)
        kbuild._dtbs_check = False
        kbuild._kselftest = True
        kbuild._extra_targets = []
        kbuild._fetch_firmware = lambda: None
        kbuild._build_with_tuxmake()
        report = f"{tmp_path}/artifacts/build_kselftest_report.tsv"
        steps = kbuild._steps
        (kselftest,) = [
            i
            for i, s in enumerate(steps)
            if s.startswith("tuxmake --runtime=null")
            and "kselftest" in s.split()
        ]
        (truncate,) = [i for i, s in enumerate(steps) if s.startswith(": >")]

        assert f"KSFT_BUILD_REPORT={report}" in steps[kselftest].split()
        assert steps[truncate] == f": > {report} || true"
        assert truncate < kselftest
        assert any(
            "$(KSFT_BUILD_REPORT_VERSION)" in s
            and s.endswith(
                f"> {tmp_path}/artifacts/kselftest_report_version.txt "
                "2>/dev/null || true"
            )
            for s in steps[kselftest:]
        )

    def test_no_kept_kernel_tree_without_kselftest(self, tmp_path, monkeypatch):
        (kernel,) = _tuxmake_invocations(tmp_path, monkeypatch, False)

        assert "--build-dir" not in kernel
        assert "KSFT_BUILD_REPORT" not in kernel

    def test_no_kselftest_build_for_dtbs_check(self, tmp_path, monkeypatch):
        (kernel,) = _tuxmake_invocations(
            tmp_path, monkeypatch, False, dtbs_check=True
        )

        assert "--build-dir" not in kernel
        assert kernel.split()[-1] == "dtbs_check"


class TestTuxmakeDtbsTargets:
    def test_dtbs_legacy_requested_with_dtbs(self, tmp_path, monkeypatch):
        (kernel,) = _tuxmake_invocations(
            tmp_path, monkeypatch, False, arch="arm64"
        )

        assert kernel.split()[-4:] == [
            "kernel",
            "modules",
            "dtbs",
            "dtbs-legacy",
        ]

    def test_no_dtbs_targets_when_disabled(self, tmp_path, monkeypatch):
        (kernel,) = _tuxmake_invocations(
            tmp_path, monkeypatch, False, arch="x86_64"
        )

        assert kernel.split()[-2:] == ["kernel", "modules"]


def _kbuild_from_params(monkeypatch, **params):
    monkeypatch.setenv("KCI_API_TOKEN", "test-token")
    params = {
        "arch": "arm64",
        "compiler": "gcc-14",
        "defconfig": "defconfig",
        "fragments": [],
        **params,
    }
    return KBuild(
        node={"artifacts": {"tarball": "https://storage.test/linux.tar.gz"}},
        jobname="kbuild-gcc-14-arm64",
        params=params,
        apiconfig="url: https://api.test\n",
    )


def _kbuild_from_json(tmp_path, monkeypatch, **params):
    kbuild = _kbuild_from_params(monkeypatch, **params)
    kbuild._storage_config = None
    kbuild._fragments_dir = None
    path = tmp_path / "kbuild.json"
    kbuild.serialize(str(path))
    return KBuild.from_json(str(path))


class TestKselftestFlag:
    def test_enabled_by_default(self, monkeypatch):
        assert _kbuild_from_params(monkeypatch)._kselftest is True

    def test_disabled_by_param(self, monkeypatch):
        kbuild = _kbuild_from_params(monkeypatch, kselftest="disable")
        assert kbuild._kselftest is False

    def test_disabled_for_dtbs_check(self, monkeypatch):
        kbuild = _kbuild_from_params(monkeypatch, dtbs_check=True)
        assert kbuild._kselftest is False

    def test_reload_keeps_enabled(self, tmp_path, monkeypatch):
        assert _kbuild_from_json(tmp_path, monkeypatch)._kselftest is True

    def test_reload_keeps_disabled_for_dtbs_check(self, tmp_path, monkeypatch):
        kbuild = _kbuild_from_json(tmp_path, monkeypatch, dtbs_check=True)
        assert kbuild._kselftest is False


class FakeStorage:
    def __init__(self):
        self.single_uploads = []
        self.archive_uploads = []

    def upload_single(self, file_path, dest_path=""):
        self.single_uploads.append((file_path, dest_path))
        return f"https://storage.test/{dest_path}/{file_path[1]}"

    def upload_archive(
        self, archive_path, file_paths, dest_path="", archive_name=None
    ):
        self.archive_uploads.append(
            (archive_path, file_paths, dest_path, archive_name)
        )
        return {
            file_dst: f"https://storage.test/{dest_path}/{file_dst}"
            for _file_src, file_dst in file_paths
        }


class TestUploadArtifacts:
    def test_tuxmake_dtbs_use_archive_upload(self, tmp_path):
        kbuild = _kbuild(tmp_path, arch="arm64")
        af_dir = tmp_path / "artifacts"
        (af_dir / "dtbs" / "nested").mkdir(parents=True)
        (af_dir / "dtbs" / "board-a.dtb").write_bytes(b"dtb-a")
        (af_dir / "dtbs" / "nested" / "board-b.dtb").write_bytes(b"dtb-b")
        (af_dir / "dtbs.tar.xz").write_bytes(b"archive")

        storage = FakeStorage()
        kbuild._get_storage = lambda: storage
        kbuild._apijobname = "kbuild-clang-arm64"
        kbuild._node = {"id": "node123", "data": {}}
        kbuild._full_artifacts = {}

        node_af = kbuild.upload_artifacts()

        assert storage.single_uploads == []
        assert len(storage.archive_uploads) == 1
        archive_path, file_paths, dest_path, archive_name = (
            storage.archive_uploads[0]
        )
        assert archive_path == str(af_dir / "dtbs.tar.xz")
        assert dest_path == "kbuild-clang-arm64-node123"
        assert archive_name == "dtbs.tar.xz"
        assert sorted(file_dst for _file_src, file_dst in file_paths) == [
            "dtbs/board-a.dtb",
            "dtbs/nested/board-b.dtb",
        ]
        assert "dtbs/board-a.dtb" in kbuild._full_artifacts
        assert "dtbs/nested/board-b.dtb" in kbuild._full_artifacts
        assert node_af["dtbs/board-a_dtb"].endswith("dtbs/board-a.dtb")

    def test_make_dtbs_use_archive_upload(self, tmp_path):
        kbuild = _kbuild(tmp_path, arch="arm64")
        kbuild._backend = "make"
        kbuild._dtbs_check = False
        af_dir = tmp_path / "artifacts"
        (af_dir / "dtbs" / "nested").mkdir(parents=True)
        (af_dir / "dtbs" / "board-a.dtb").write_bytes(b"dtb-a")
        (af_dir / "dtbs" / "nested" / "board-b.dtb").write_bytes(b"dtb-b")
        (af_dir / "dtbs.tar.xz").write_bytes(b"archive")
        kbuild._artifacts = ["dtbs.tar.xz"]
        kbuild.verify_build()

        storage = FakeStorage()
        kbuild._get_storage = lambda: storage
        kbuild._apijobname = "kbuild-gcc-arm64"
        kbuild._node = {"id": "node123", "data": {}}
        kbuild._full_artifacts = {}

        node_af = kbuild.upload_artifacts()

        assert storage.single_uploads == []
        assert len(storage.archive_uploads) == 1
        archive_path, file_paths, _dest_path, archive_name = (
            storage.archive_uploads[0]
        )
        assert archive_path == str(af_dir / "dtbs.tar.xz")
        assert archive_name == "dtbs.tar.xz"
        assert sorted(file_dst for _file_src, file_dst in file_paths) == [
            "dtbs/board-a.dtb",
            "dtbs/nested/board-b.dtb",
        ]
        assert node_af["dtbs/board-a_dtb"].endswith("dtbs/board-a.dtb")


class TestPackageDtbs:
    def test_dtbs_are_packed_into_archive(self, tmp_path):
        kbuild = _kbuild(tmp_path, arch="arm64")
        kbuild._package_dtbs()
        steps = "\n".join(kbuild._steps)
        af_dir = kbuild._af_dir
        assert f"tar -C {af_dir} -cJf {af_dir}/dtbs.tar.xz dtbs" in steps
        # the archive is only built when at least one dtb was produced
        assert "-print -quit" in steps
        assert "dtbs.tar.xz" in kbuild._artifacts

    def test_archive_dropped_when_no_dtbs_built(self, tmp_path):
        kbuild = _kbuild(tmp_path, arch="arm64")
        kbuild._package_dtbs()
        kbuild.verify_build()
        assert "dtbs.tar.xz" not in kbuild._artifacts


class TestTarballDownload:
    FILES_URL = (
        "https://files.kernelci.org/linux-next-master-next-20261030.tar.gz"
    )

    def _steps(self, tmp_path, url):
        kbuild = _kbuild(tmp_path)
        kbuild._srctarball = url
        kbuild._add_tarball_download()
        return kbuild._steps

    def test_files_url_tries_cluster_cache_first(self, tmp_path):
        script = "\n".join(self._steps(tmp_path, self.FILES_URL))
        assert "getent hosts tarball-cache" in script
        assert (
            '"http://tarball-cache/linux-next-master-next-20261030.tar.gz"'
            in script
        )
        # direct download kept as the fallback, after the cache attempt
        direct = f'wget -c -t 10 --retry-on-host-error "{self.FILES_URL}"'
        assert script.index("tarball-cache") < script.index(direct)

    def test_other_urls_download_directly(self, tmp_path):
        url = "https://storage.example.org/linux.tar.gz"
        assert self._steps(tmp_path, url) == [
            f'wget -c -t 10 --retry-on-host-error "{url}" -O linux.tgz'
        ]

    def test_falls_back_when_cache_absent(self, tmp_path):
        """Run the generated shell with stub getent/wget under set -e"""
        import subprocess

        bindir = tmp_path / "bin"
        bindir.mkdir()
        log = tmp_path / "wget.log"
        (bindir / "getent").write_text("#!/bin/sh\nexit 2\n")
        (bindir / "wget").write_text(
            f'#!/bin/sh\necho "$@" >> {log}\n'
            'while [ $# -gt 0 ]; do [ "$1" = -O ] && echo data > "$2"; '
            "shift; done\n"
        )
        for f in bindir.iterdir():
            f.chmod(0o755)
        script = "set -eE -o pipefail\ntrap 'exit 99' ERR\n" + "\n".join(
            self._steps(tmp_path, self.FILES_URL)
        )
        env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
        subprocess.run(
            ["bash", "-c", script], cwd=tmp_path, env=env, check=True
        )
        calls = log.read_text().splitlines()
        assert len(calls) == 1 and self.FILES_URL in calls[0]
        assert (tmp_path / "linux.tgz").exists()


class TestBoundedNetworkRetry:
    """Tests for bounded network readiness/retry handling in kernelci.kbuild."""

    URL = "https://storage.kernelci.org/fragments/test.config?token=secret123"

    @staticmethod
    def _mock_response(status_code=200, content=b"CONFIG_FOO=y\n"):
        resp = unittest.mock.MagicMock()
        resp.status_code = status_code
        resp.content = content
        return resp

    def test_immediate_success(self):
        from kernelci.kbuild import _request_with_retry

        with (
            unittest.mock.patch(
                "kernelci.kbuild.requests.get",
                return_value=self._mock_response(200, b"ok"),
            ) as mock_get,
            unittest.mock.patch("kernelci.kbuild.time.sleep") as mock_sleep,
        ):
            resp = _request_with_retry(self.URL)
            assert resp.content == b"ok"
            assert mock_get.call_count == 1
            assert mock_get.call_args.kwargs["timeout"] == (5.0, 15.0)
            mock_sleep.assert_not_called()

    def test_initial_failures_then_recovery(self):
        from kernelci.kbuild import _request_with_retry

        side_effects = [
            socket.gaierror("Temporary failure in name resolution"),
            requests.exceptions.ConnectTimeout("connect timed out"),
            self._mock_response(503),
            self._mock_response(200, b"recovered"),
        ]
        with (
            unittest.mock.patch(
                "kernelci.kbuild.requests.get", side_effect=side_effects
            ) as mock_get,
            unittest.mock.patch("kernelci.kbuild.time.sleep") as mock_sleep,
        ):
            resp = _request_with_retry(
                self.URL, deadline_sec=30.0, retry_interval=2.0
            )
            assert resp.content == b"recovered"
            assert mock_get.call_count == 4
            assert mock_sleep.call_count == 3

    @pytest.mark.parametrize(
        "exc",
        [
            socket.gaierror("Name or service not known"),
            requests.exceptions.ConnectTimeout("connect timed out"),
            requests.exceptions.ReadTimeout("read timed out"),
            requests.exceptions.ConnectionError("connection refused"),
        ],
    )
    def test_transient_network_errors_exhaust_and_sanitize_url(self, exc):
        from kernelci.kbuild import KBuildInfraError, _request_with_retry

        with (
            unittest.mock.patch(
                "kernelci.kbuild.requests.get", side_effect=exc
            ),
            unittest.mock.patch(
                "kernelci.kbuild.time.monotonic",
                side_effect=[0.0, 0.1, 1.0, 2.0, 3.0, 6.0, 6.0],
            ),
            unittest.mock.patch("kernelci.kbuild.time.sleep"),
        ):
            with pytest.raises(KBuildInfraError) as info:
                _request_with_retry(
                    self.URL, deadline_sec=5.0, retry_interval=2.0
                )
            msg = str(info.value)
            assert "storage.kernelci.org" in msg
            assert "secret123" not in msg
            assert "6.0s" in msg

    def test_repeated_non_success_http_responses_bounded(self):
        from kernelci.kbuild import KBuildInfraError, _request_with_retry

        with (
            unittest.mock.patch(
                "kernelci.kbuild.requests.get",
                return_value=self._mock_response(503),
            ) as mock_get,
            unittest.mock.patch(
                "kernelci.kbuild.time.monotonic",
                side_effect=[0.0, 0.5, 2.5, 3.0, 5.5, 5.5],
            ),
            unittest.mock.patch("kernelci.kbuild.time.sleep") as mock_sleep,
        ):
            with pytest.raises(KBuildInfraError):
                _request_with_retry(
                    self.URL, deadline_sec=5.0, retry_interval=2.0
                )
            assert mock_get.call_count == 2
            assert mock_sleep.call_count == 1

    def test_programming_error_not_swallowed(self):
        from kernelci.kbuild import _request_with_retry

        with unittest.mock.patch(
            "kernelci.kbuild.requests.get",
            side_effect=requests.exceptions.MissingSchema("Invalid URL"),
        ):
            with pytest.raises(requests.exceptions.MissingSchema):
                _request_with_retry("not-a-valid-url")

    def test_write_script_reports_infra_failure_on_network_exhaustion(
        self, tmp_path
    ):
        from kernelci.kbuild import KBuildInfraError

        kbuild = _kbuild(tmp_path)
        with (
            unittest.mock.patch.object(
                kbuild,
                "_generate_script",
                side_effect=KBuildInfraError(
                    "Service 'storage.kernelci.org' unreachable after 60.0s"
                ),
            ),
            unittest.mock.patch.object(
                kbuild, "submit_failure"
            ) as mock_submit_failure,
        ):
            with pytest.raises(KBuildInfraError):
                kbuild.write_script(str(tmp_path / "build.sh"))
            mock_submit_failure.assert_called_once_with(
                "Service 'storage.kernelci.org' unreachable after 60.0s"
            )


class TestPythonTemplateNetworkReadiness:
    """Verify rendered runtime template uses bounded KernelCI service checks."""

    @staticmethod
    def _render_python_template():
        from pathlib import Path

        from jinja2 import Environment, FileSystemLoader

        templates = Path(__file__).parents[1] / "config" / "runtime"
        env = Environment(loader=FileSystemLoader(templates))
        env.globals["kci_yaml_dump"] = lambda data: (
            "api:\n  url: https://api.kernelci.org\n"
        )
        template = env.get_template("base/python.jinja2")
        return template.render(
            runtime="docker",
            api_config={"url": "https://api.kernelci.org"},
            storage_config={},
            node={"id": "node-1", "kind": "kbuild"},
            name="kbuild-test",
            always_exit_0=False,
        )

    def test_no_google_probe_and_bounded_retry_present(self):
        rendered = self._render_python_template()
        assert "google.com" not in rendered
        assert "time.monotonic()" in rendered
        assert "REQUEST_TIMEOUT = (5.0, 15.0)" in rendered
        assert "InfraReadinessError" in rendered
        compile(rendered, "python.jinja2", "exec")
