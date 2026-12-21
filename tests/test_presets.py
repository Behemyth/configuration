"""Verify the shared catalog and rendered native presets."""

import json
import io
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml
from copier import run_copy, run_update
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[1]
CATALOG = Path("template/tool/catalog.json")
PREVIOUS_OVERLAY = "0bebc298a52eb3868c947f3326e5782b81f2ecab"
HOSTS = {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}
ARCHES = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}
EXPECTED = {
    "windows-x64-msvc": {"Debug": "debug", "Development": "development", "Release": "release"},
    "windows-arm64-msvc": {"Debug": "arm64-debug", "Development": "arm64-development", "Release": "arm64-release"},
    "linux-x64-clang-libcxx": {"Debug": "debug", "Development": "development", "Release": "release"},
    "linux-arm64-clang-libcxx": {"Debug": "arm64-debug", "Development": "arm64-development", "Release": "arm64-release"},
    "linux-x64-clang-libcxx-sanitize": {"Debug": "sanitize"},
    "macos-arm64-clang-libcxx": {"Debug": "debug", "Development": "development", "Release": "release"},
}


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=no_duplicate_keys)


def validate_catalog(catalog):
    schema = read_json(ROOT / "catalog.schema.json")
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(catalog)
    selections = set()
    for name, target in catalog["targets"].items():
        for configuration, selection in target["configurations"].items():
            if configuration not in catalog["published"]:
                raise ValueError(f"{name}: no published mapping for {configuration}")
            key = target["os"], selection["cmake"]
            if key in selections:
                raise ValueError(f"duplicate CMake selection: {key}")
            selections.add(key)
    for cross in catalog["cross-builds"]:
        if cross["target"] not in catalog["targets"]:
            raise ValueError(f"unknown cross-build target: {cross['target']}")


class PresetTemplateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        shutil.copy2(ROOT / "copier.yml", self.source)
        shutil.copytree(ROOT / "includes", self.source / "includes")
        shutil.copytree(ROOT / "template", self.source / "template")

    def render(self, presets=True, benchmarks=False):
        destination = self.root / f"project-{presets}-{benchmarks}"
        run_copy(
            str(self.source), destination, defaults=True, quiet=True,
            data={"use_cmake_presets": presets, "use_benchmarks": benchmarks},
        )
        return destination

    def test_catalog_validation(self):
        catalog = read_json(ROOT / CATALOG)
        validate_catalog(catalog)
        self.assertEqual(
            {name: {c: v["cmake"] for c, v in t["configurations"].items()}
             for name, t in catalog["targets"].items()},
            EXPECTED,
        )
        self.assertEqual(catalog["published"], {"Debug": "Debug", "Development": "Release", "Release": "Release"})
        self.assertEqual(catalog["cross-builds"], [{"os": "windows", "arch": "x64", "target": "windows-arm64-msvc"}])
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            json.loads('{"a": 1, "a": 2}', object_pairs_hook=no_duplicate_keys)
        catalog["targets"]["windows-x64-msvc"]["compiler"] = "gcc"
        with self.assertRaises(ValidationError):
            validate_catalog(catalog)
        catalog["targets"]["windows-x64-msvc"]["compiler"] = "msvc"
        catalog["cross-builds"][0]["target"] = "missing"
        with self.assertRaisesRegex(ValueError, "unknown cross-build target"):
            validate_catalog(catalog)
        catalog["cross-builds"].clear()
        catalog["targets"]["windows-arm64-msvc"]["configurations"]["Debug"]["cmake"] = "debug"
        with self.assertRaisesRegex(ValueError, "duplicate CMake selection"):
            validate_catalog(catalog)
        catalog["targets"]["windows-arm64-msvc"]["configurations"]["Debug"]["cmake"] = "unique"
        del catalog["published"]["Debug"]
        with self.assertRaisesRegex(ValueError, "no published mapping"):
            validate_catalog(catalog)

    def test_rendered_graphs_and_workflow(self):
        for benchmarks in (False, True):
            with self.subTest(benchmarks=benchmarks):
                project = self.render(benchmarks=benchmarks)
                self.assertEqual((project / "tool/catalog.json").read_bytes(), (ROOT / CATALOG).read_bytes())
                self.assertFalse((project / "tool/identities.toml").exists())
                root = read_json(project / "CMakePresets.json")
                self.assertEqual(root["include"], ["tool/cmake/platform/hosts/${hostSystemName}/CMakePresets.json"])
                common = read_json(project / "tool/cmake/platform/common/CMakePresets.json")
                common_tests = {entry["name"]: entry for entry in common["testPresets"]}
                if benchmarks:
                    self.assertEqual(common_tests["default"]["filter"]["exclude"]["label"], "benchmark")
                    self.assertEqual(common_tests["default-bench"]["filter"]["include"]["label"], "benchmark")
                else:
                    self.assertNotIn("filter", common_tests["default"])
                    self.assertNotIn("default-bench", common_tests)
                workflow = yaml.safe_load((project / ".github/workflows/native-check.yml").read_text())
                identity = workflow[True]["workflow_dispatch"]["inputs"]["identity"]
                self.assertEqual(identity["default"], "all")
                self.assertEqual(identity["options"], ["all", *EXPECTED])
                self.assertEqual(set(workflow[True]), {"pull_request", "merge_group", "workflow_dispatch"})
                self.assertEqual(workflow["permissions"], {"contents": "read"})
                check = workflow["jobs"]["check"]
                targeted = workflow["jobs"]["development-check"]
                self.assertRegex(check["uses"], r"^Behemyth/\.github/\.github/workflows/native-check\.yml@[0-9a-f]{40}$")
                self.assertEqual(targeted["uses"], check["uses"])
                self.assertEqual(check["if"], "github.event_name != 'workflow_dispatch'")
                self.assertEqual(targeted["if"], "github.event_name == 'workflow_dispatch'")
                self.assertEqual(targeted["with"], {
                    **check["with"],
                    "targeted": "${{ inputs.identity != 'all' }}",
                    "target-identity": "${{ inputs.identity != 'all' && inputs.identity || '' }}",
                })
                catalog = read_json(project / "tool/catalog.json")
                for directory, os_name in HOSTS.items():
                    document = read_json(project / "tool/cmake/platform/hosts" / directory / "CMakePresets.json")
                    self.assertEqual(document["include"], ["../../common/CMakePresets.json"])
                    by_kind = {kind: {p["name"]: p for p in document[kind]}
                               for kind in ("configurePresets", "buildPresets", "testPresets", "workflowPresets")}
                    targets = {n: t for n, t in catalog["targets"].items() if t["os"] == os_name}
                    names = {s["cmake"] for t in targets.values() for s in t["configurations"].values()}
                    self.assertEqual({n for n, p in by_kind["configurePresets"].items() if not p.get("hidden")}, names)
                    self.assertEqual(set(by_kind["buildPresets"]), names)
                    self.assertEqual(set(by_kind["workflowPresets"]), names)
                    benches = {f"{n}-bench" for n, t in targets.items() if "Release" in t["configurations"]} if benchmarks else set()
                    self.assertEqual(set(by_kind["testPresets"]), names | benches)
                    base = by_kind["configurePresets"][f"{os_name}-base"]
                    self.assertEqual(base["generator"], "Ninja")
                    self.assertEqual(base["cacheVariables"]["CMAKE_EXPORT_COMPILE_COMMANDS"], "ON")
                    self.assertTrue(base["cacheVariables"]["CMAKE_PROJECT_TOP_LEVEL_INCLUDES"].endswith("/tool/cmake/dependencies.cmake"))
                    self.assertEqual(by_kind["configurePresets"][f"{os_name}-development"]["cacheVariables"]["CMAKE_MAP_IMPORTED_CONFIG_DEVELOPMENT"], "Release")
                    for name, target in targets.items():
                        toolchain = by_kind["configurePresets"][f"{name}-toolchain"]
                        self.assertEqual(toolchain["cacheVariables"]["SYNODIC_BUILD_IDENTITY"], name)
                        self.assertNotIn("toolchainFile", toolchain)
                        if target.get("variant") == "sanitize":
                            self.assertIn("-fsanitize=address,undefined", toolchain["cacheVariables"]["CMAKE_CXX_FLAGS_INIT"])
                        if os_name == "windows":
                            self.assertEqual(toolchain["architecture"], {"value": target["arch"], "strategy": "external"})
                            self.assertEqual(toolchain["cacheVariables"]["CMAKE_CXX_COMPILER"], "cl")
                        else:
                            self.assertEqual(toolchain["cacheVariables"]["CMAKE_CXX_COMPILER"], "clang++")
                            self.assertIn("-stdlib=libc++", toolchain["cacheVariables"]["CMAKE_CXX_FLAGS_INIT"])
                        for configuration, selection in target["configurations"].items():
                            selected = selection["cmake"]
                            preset = by_kind["configurePresets"][selected]
                            self.assertEqual(preset["binaryDir"], f"${{sourceDir}}/build/{name}/{configuration.lower()}")
                            self.assertEqual(preset["cacheVariables"]["CMAKE_BUILD_TYPE"], configuration)
                            self.assertEqual(by_kind["buildPresets"][selected]["configurePreset"], selected)
                            self.assertEqual(by_kind["testPresets"][selected]["configurePreset"], selected)
                            self.assertEqual(by_kind["workflowPresets"][selected]["steps"],
                                             [{"type": kind, "name": selected} for kind in ("configure", "build", "test")])
                        if f"{name}-bench" in benches:
                            self.assertEqual(by_kind["testPresets"][f"{name}-bench"]["configurePreset"], target["configurations"]["Release"]["cmake"])
                subprocess.run(["cmake", "--list-presets=all"], cwd=project, check=True, capture_output=True, text=True)

    def test_optional_presets_and_catalog_names(self):
        project = self.render(presets=False)
        self.assertTrue((project / "tool/catalog.json").is_file())
        self.assertFalse((project / "CMakePresets.json").exists())
        self.assertFalse(any(path.is_file() for path in (project / "tool/cmake").rglob("*")))
        self.assertFalse((project / ".github/workflows/native-check.yml").exists())
        path = self.source / CATALOG
        catalog = read_json(path)
        catalog["targets"]["windows-x64-msvc"]["configurations"]["Development"]["cmake"] = "renamed-development"
        path.write_text(json.dumps(catalog), encoding="utf-8")
        project = self.render()
        graph = read_json(project / "tool/cmake/platform/hosts/Windows/CMakePresets.json")
        for kind in ("configurePresets", "buildPresets", "testPresets", "workflowPresets"):
            self.assertIn("renamed-development", {entry["name"] for entry in graph[kind]})

    def test_native_workflows_and_dependency_glue(self):
        project = self.render()
        (project / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 4.0)\nproject(probe LANGUAGES NONE)\n'
            'if(DEFINED ENV{EXPECT_DEPENDENCIES} AND NOT PROBE_DEPENDENCIES_LOADED)\n'
            '  message(FATAL_ERROR "Dependency glue was not loaded")\nendif()\n'
            'enable_testing()\nadd_test(NAME smoke COMMAND "${CMAKE_COMMAND}" -E true)\n', encoding="utf-8")
        os_name = HOSTS[platform.system()]
        arch = ARCHES[platform.machine().lower()]
        catalog = read_json(project / "tool/catalog.json")
        name, target = next((n, t) for n, t in catalog["targets"].items()
                            if t["os"] == os_name and t["arch"] == arch and "variant" not in t)
        development = target["configurations"]["Development"]["cmake"]
        debug = target["configurations"]["Debug"]["cmake"]
        missing = subprocess.run(["cmake", "--preset", development], cwd=project, capture_output=True, text=True, check=True)
        self.assertIn("Dependencies are not prepared", missing.stderr)
        glue = project / "build" / name / "deps/dependencies.cmake"
        glue.parent.mkdir(parents=True)
        glue.write_text('message(FATAL_ERROR "invalid dependency glue")\n', encoding="utf-8")
        invalid = subprocess.run(["cmake", "--preset", debug], cwd=project, capture_output=True, text=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("invalid dependency glue", invalid.stderr)
        glue.write_text("set(PROBE_DEPENDENCIES_LOADED TRUE)\n", encoding="utf-8")
        environment = dict(os.environ, EXPECT_DEPENDENCIES="1")
        for selection in target["configurations"].values():
            subprocess.run(["cmake", "--workflow", "--preset", selection["cmake"]], cwd=project,
                           env=environment, check=True, capture_output=True, text=True)
        custom_root = project / "custom build"
        custom_glue = custom_root / name / "deps/dependencies.cmake"
        custom_glue.parent.mkdir(parents=True)
        custom_glue.write_text("set(PROBE_DEPENDENCIES_LOADED TRUE)\n", encoding="utf-8")
        subprocess.run(["cmake", "--preset", development, f"-DSYNODIC_DEPENDENCIES_ROOT={custom_root}"],
                       cwd=project, env=environment, check=True, capture_output=True, text=True)
        invalid = subprocess.run(["cmake", "--preset", development, "-DSYNODIC_DEPENDENCIES_ROOT=relative"],
                                 cwd=project, capture_output=True, text=True)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("must be an absolute path", invalid.stderr)

    def test_compilation_database_for_each_configuration(self):
        os_name = HOSTS[platform.system()]
        compiler = "cl" if os_name == "windows" else "clang"
        if not shutil.which(compiler):
            self.skipTest(f"{compiler} is not available in the active environment")
        project = self.render()
        (project / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 4.0)\nproject(probe LANGUAGES C)\n'
            'add_executable(probe main.c)\n', encoding="utf-8")
        (project / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
        arch = ARCHES[platform.machine().lower()]
        catalog = read_json(project / "tool/catalog.json")
        name, target = next((n, t) for n, t in catalog["targets"].items()
                            if t["os"] == os_name and t["arch"] == arch and "variant" not in t)
        for configuration, selection in target["configurations"].items():
            preset = selection["cmake"]
            subprocess.run(["cmake", "--preset", preset], cwd=project, check=True, capture_output=True, text=True)
            subprocess.run(["cmake", "--build", "--preset", preset], cwd=project, check=True, capture_output=True, text=True)
            tree = project / "build" / name / configuration.lower()
            commands = read_json(tree / "compile_commands.json")
            self.assertEqual(len(commands), 1)
            self.assertEqual(Path(commands[0]["directory"]).resolve(), tree.resolve())
            self.assertEqual(Path(commands[0]["file"]).resolve(), (project / "main.c").resolve())

    def test_copier_update_removes_obsolete_files(self):
        source = self.root / "versioned"
        source.mkdir()
        archive = subprocess.run(
            ["git", "-C", str(ROOT), "archive", PREVIOUS_OVERLAY], check=True, capture_output=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(source, filter="data")

        def git(cwd, *args):
            return subprocess.run(
                ["git", "-c", "core.ignorecase=false", "-C", str(cwd), *args],
                check=True, capture_output=True, text=True,
            ).stdout

        def commit(cwd, message):
            git(cwd, "add", "-A")
            git(cwd, "-c", "user.name=Overlay Test", "-c", "user.email=overlay@example.invalid",
                "commit", "-m", message)

        git(source, "init")
        commit(source, "old")
        git(source, "tag", "v1.0.0")
        project = self.root / "consumer"
        run_copy(str(source), project, vcs_ref="v1.0.0", defaults=True, quiet=True,
                 data={"use_cmake_presets": True, "use_benchmarks": True})
        (project / "project-owned.txt").write_text("unchanged\n", encoding="utf-8")
        git(project, "init")
        commit(project, "consumer")

        for directory in ("includes", "template"):
            shutil.rmtree(source / directory)
            shutil.copytree(ROOT / directory, source / directory)
        shutil.copy2(ROOT / "copier.yml", source)
        commit(source, "new")
        git(source, "tag", "v2.0.0")
        run_update(project, vcs_ref="v2.0.0", defaults=True, overwrite=True, quiet=True)
        self.assertFalse((project / "tool/identities.toml").exists())
        for old in ("windows", "linux", "mac"):
            self.assertFalse((project / "tool/cmake/platform" / old / "CMakePresets.json").exists())
        for host in HOSTS:
            self.assertTrue((project / "tool/cmake/platform/hosts" / host / "CMakePresets.json").is_file())
        self.assertEqual((project / "tool/catalog.json").read_bytes(), (ROOT / CATALOG).read_bytes())
        self.assertEqual((project / "project-owned.txt").read_text(encoding="utf-8"), "unchanged\n")
        self.assertFalse(list(project.rglob("*.rej")))
        git(project, "add", "-A")
        commit(project, "updated")
        before = git(project, "status", "--porcelain")
        run_update(project, vcs_ref="v2.0.0", defaults=True, overwrite=True, quiet=True)
        self.assertEqual(git(project, "status", "--porcelain"), before)


if __name__ == "__main__":
    unittest.main()
