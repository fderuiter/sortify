import os

import yaml


def _load_release_workflow():
    workflow_path = os.path.join(".github", "workflows", "release.yml")
    assert os.path.exists(workflow_path), f"Workflow file missing: {workflow_path}"
    with open(workflow_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _steps_using(steps, action):
    return [s for s in steps if action in s.get("uses", "")]


def test_release_workflow_attestations_and_sbom():
    """
    Verify that .github/workflows/release.yml correctly configures:
    1. A read-only token by default, with write scopes only on the publish job.
    2. Anchore Syft CycloneDX SBOM generation in the build job.
    3. Build provenance attestation step (actions/attest-build-provenance).
    4. SBOM attestation step (actions/attest-sbom).
    5. SBOM asset upload in GitHub Release upload step.
    """
    workflow = _load_release_workflow()
    jobs = workflow.get("jobs", {})

    # 1. Least privilege: the build runs on PRs and executes third-party code.
    assert workflow.get("permissions") == {"contents": "read"}
    assert "build-binaries" in jobs
    assert "publish" in jobs
    assert "permissions" not in jobs["build-binaries"]
    publish = jobs["publish"]
    assert publish.get("permissions") == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert publish.get("needs") == "build-binaries"
    assert publish.get("if") == "github.event_name == 'release'"

    build_steps = jobs["build-binaries"].get("steps", [])
    checkouts = _steps_using(build_steps, "actions/checkout")
    assert checkouts and all(
        s.get("with", {}).get("persist-credentials") is False for s in checkouts
    )

    # 2. Anchore Syft SBOM steps check (scoped to shipped bundle and model archive)
    syft_steps = _steps_using(build_steps, "anchore/sbom-action")
    assert len(syft_steps) == 2, (
        "Expected anchore/sbom-action steps for both binary bundle and model archive in release.yml"
    )
    binary_syft_steps = [
        s
        for s in syft_steps
        if s.get("with", {}).get("output-file")
        == "dist/${{ matrix.artifact_name }}.sbom.json"
    ]
    assert len(binary_syft_steps) == 1
    assert "if" not in binary_syft_steps[0]
    syft_with = binary_syft_steps[0].get("with", {})
    assert syft_with.get("path") == "dist/smart-autosorter"
    assert "file" not in syft_with
    assert syft_with.get("format") == "cyclonedx-json"
    assert syft_with.get("upload-artifact") is False
    assert syft_with.get("upload-release-assets") is False

    model_syft_steps = [
        s
        for s in syft_steps
        if s.get("with", {}).get("output-file")
        == "dist/smart-autosorter-models.zip.sbom.json"
    ]
    assert len(model_syft_steps) == 1
    assert model_syft_steps[0].get("if") == "runner.os == 'Linux'"
    model_syft_with = model_syft_steps[0].get("with", {})
    assert model_syft_with.get("file") == "dist/smart-autosorter-models.zip"
    assert "path" not in model_syft_with
    assert model_syft_with.get("format") == "cyclonedx-json"
    assert model_syft_with.get("upload-artifact") is False
    assert model_syft_with.get("upload-release-assets") is False
    assert (model_syft_steps[0].get("env") or {}).get(
        "SYFT_FILE_METADATA_SELECTION"
    ) == "all"

    upload_artifact_steps = _steps_using(build_steps, "actions/upload-artifact")
    assert len(upload_artifact_steps) == 2

    os_upload_steps = [
        s
        for s in upload_artifact_steps
        if s.get("with", {}).get("name") == "release-${{ runner.os }}"
    ]
    assert len(os_upload_steps) == 1
    assert "if" not in os_upload_steps[0]
    uploaded_build_paths = {
        line.strip()
        for line in os_upload_steps[0].get("with", {}).get("path", "").splitlines()
        if line.strip()
    }
    assert uploaded_build_paths == {
        "dist/${{ matrix.artifact_name }}",
        "dist/${{ matrix.artifact_name }}.sha256",
        "dist/${{ matrix.artifact_name }}.sbom.json",
    }

    model_upload_steps = [
        s
        for s in upload_artifact_steps
        if s.get("with", {}).get("name") == "release-models"
    ]
    assert len(model_upload_steps) == 1
    assert model_upload_steps[0].get("if") == "runner.os == 'Linux'"
    uploaded_model_paths = {
        line.strip()
        for line in model_upload_steps[0].get("with", {}).get("path", "").splitlines()
        if line.strip()
    }
    assert uploaded_model_paths == {
        "dist/smart-autosorter-models.zip",
        "dist/smart-autosorter-models.zip.sha256",
        "dist/smart-autosorter-models.zip.sbom.json",
    }

    publish_steps = publish.get("steps", [])

    download_artifact_steps = _steps_using(publish_steps, "actions/download-artifact")
    assert len(download_artifact_steps) == 2
    model_download_steps = [
        s
        for s in download_artifact_steps
        if s.get("with", {}).get("name") == "release-models"
    ]
    assert len(model_download_steps) == 1
    assert model_download_steps[0].get("if") == "matrix.os_name == 'Linux'"
    assert model_download_steps[0].get("with", {}).get("path") == "dist"

    # 3. Build provenance attestation step check
    provenance_steps = _steps_using(publish_steps, "actions/attest-build-provenance")
    assert len(provenance_steps) > 0, (
        "Missing actions/attest-build-provenance step in release.yml"
    )
    prov_with = provenance_steps[0].get("with", {})
    assert "${{ matrix.artifact_name }}" in prov_with.get("subject-path", "")

    model_prov_steps = [
        s
        for s in provenance_steps
        if s.get("with", {}).get("subject-path") == "dist/smart-autosorter-models.zip"
    ]
    assert len(model_prov_steps) == 1, (
        "Missing actions/attest-build-provenance step for model weights in release.yml"
    )
    assert model_prov_steps[0].get("if") == "matrix.os_name == 'Linux'"

    # 4. SBOM attestation step check
    attest_sbom_steps = _steps_using(publish_steps, "actions/attest-sbom")
    assert len(attest_sbom_steps) == 2, (
        "Expected actions/attest-sbom steps for both binary archives and model weights in release.yml"
    )
    binary_attest_steps = [
        s
        for s in attest_sbom_steps
        if s.get("with", {}).get("subject-path") == "dist/${{ matrix.artifact_name }}"
    ]
    assert len(binary_attest_steps) == 1
    assert "if" not in binary_attest_steps[0]
    sbom_attest_with = binary_attest_steps[0].get("with", {})
    assert (
        sbom_attest_with.get("sbom-path")
        == "dist/${{ matrix.artifact_name }}.sbom.json"
    )

    model_attest_steps = [
        s
        for s in attest_sbom_steps
        if s.get("with", {}).get("subject-path") == "dist/smart-autosorter-models.zip"
    ]
    assert len(model_attest_steps) == 1, (
        "Missing actions/attest-sbom step for model weights in release.yml"
    )
    assert model_attest_steps[0].get("if") == "matrix.os_name == 'Linux'"
    assert (
        model_attest_steps[0].get("with", {}).get("sbom-path")
        == "dist/smart-autosorter-models.zip.sbom.json"
    )

    assert publish_steps.index(model_download_steps[0]) < publish_steps.index(
        model_prov_steps[0]
    )
    assert publish_steps.index(model_download_steps[0]) < publish_steps.index(
        model_attest_steps[0]
    )

    # 5. Upload Release Artifacts step check
    release_steps = _steps_using(publish_steps, "softprops/action-gh-release")
    assert len(release_steps) > 0, (
        "Missing softprops/action-gh-release step in release.yml"
    )
    files = release_steps[0].get("with", {}).get("files", "")
    assert "dist/${{ matrix.artifact_name }}.sbom.json" in files
    assert "smart-autosorter-models.zip.sbom.json" not in files


def test_publish_matrix_matches_build_matrix():
    """Every built archive is published, and artifact names line up across jobs."""
    jobs = _load_release_workflow()["jobs"]
    built = {
        e["artifact_name"]
        for e in jobs["build-binaries"]["strategy"]["matrix"]["include"]
    }
    published = {
        e["artifact_name"] for e in jobs["publish"]["strategy"]["matrix"]["include"]
    }
    assert built == published

    upload = _steps_using(jobs["build-binaries"]["steps"], "actions/upload-artifact")
    download = _steps_using(jobs["publish"]["steps"], "actions/download-artifact")
    assert [s["with"]["name"] for s in upload] == [
        "release-${{ runner.os }}",
        "release-models",
    ]
    assert [s["with"]["name"] for s in download] == [
        "release-${{ matrix.os_name }}",
        "release-models",
    ]
    assert upload[1].get("if") == "runner.os == 'Linux'"
    assert download[1].get("if") == "matrix.os_name == 'Linux'"
    os_names = {e["os_name"] for e in jobs["publish"]["strategy"]["matrix"]["include"]}
    # runner.os values on GitHub-hosted runners
    assert os_names == {"Windows", "Linux", "macOS"}


def test_release_workflow_unified_python_checksums_lf_format(tmp_path):
    """Verify release.yml uses one shell: python checksum step writing lowercase LF .sha256 files."""
    import hashlib
    import re
    import shutil
    import subprocess
    import sys

    workflow = _load_release_workflow()
    build_steps = workflow["jobs"]["build-binaries"]["steps"]

    for step in build_steps:
        run_body = step.get("run", "")
        assert "Get-FileHash" not in run_body
        assert "Out-File" not in run_body
        assert "shasum -a 256" not in run_body

    checksum_steps = [s for s in build_steps if "checksum" in s.get("name", "").lower()]
    assert len(checksum_steps) == 1
    checksum_step = checksum_steps[0]
    assert "if" not in checksum_step
    assert checksum_step.get("shell") == "python"
    assert (checksum_step.get("env") or {}).get(
        "ARTIFACT_NAME"
    ) == "${{ matrix.artifact_name }}"

    script = checksum_step.get("run", "")
    assert "hashlib.sha256" in script

    archive_win_idx = next(
        i
        for i, s in enumerate(build_steps)
        if s.get("name") == "Package as Archive (Windows)"
    )
    archive_unix_idx = next(
        i
        for i, s in enumerate(build_steps)
        if s.get("name") == "Package as Archive (Unix)"
    )
    checksum_idx = build_steps.index(checksum_step)
    first_sbom_idx = next(
        i
        for i, s in enumerate(build_steps)
        if "anchore/sbom-action" in s.get("uses", "")
    )
    assert max(archive_win_idx, archive_unix_idx) < checksum_idx < first_sbom_idx

    sha256_line_re = re.compile(r"^[0-9a-f]{64}  [^\r\n]+\n$")

    for runner_os, artifact_name, expects_models_sha in (
        ("Windows", "smart-autosorter-Windows.zip", False),
        ("macOS", "smart-autosorter-macOS.tar.gz", False),
        ("Linux", "smart-autosorter-Linux.tar.gz", True),
    ):
        case_dir = tmp_path / runner_os
        dist_dir = case_dir / "dist"
        dist_dir.mkdir(parents=True)

        os_payload = f"binary-archive-{runner_os}".encode("utf-8")
        models_payload = b"sidecar-models-payload"
        (dist_dir / artifact_name).write_bytes(os_payload)
        (dist_dir / "smart-autosorter-models.zip").write_bytes(models_payload)

        env = os.environ.copy()
        env["ARTIFACT_NAME"] = artifact_name
        env["RUNNER_OS"] = runner_os

        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=case_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout

        os_sha_file = dist_dir / f"{artifact_name}.sha256"
        assert os_sha_file.is_file()
        raw_bytes = os_sha_file.read_bytes()
        assert b"\r" not in raw_bytes
        decoded = raw_bytes.decode("utf-8")
        assert sha256_line_re.match(decoded)
        expected_os_hex = hashlib.sha256(os_payload).hexdigest().lower()
        assert decoded == f"{expected_os_hex}  {artifact_name}\n"

        models_sha_file = dist_dir / "smart-autosorter-models.zip.sha256"
        if expects_models_sha:
            assert models_sha_file.is_file()
            models_raw = models_sha_file.read_bytes()
            assert b"\r" not in models_raw
            models_decoded = models_raw.decode("utf-8")
            assert sha256_line_re.match(models_decoded)
            expected_models_hex = hashlib.sha256(models_payload).hexdigest().lower()
            assert (
                models_decoded
                == f"{expected_models_hex}  smart-autosorter-models.zip\n"
            )

            sha256sum_bin = shutil.which("sha256sum")
            if sha256sum_bin:
                for sha_path in (os_sha_file, models_sha_file):
                    chk = subprocess.run(
                        [sha256sum_bin, "-c", sha_path.name],
                        cwd=dist_dir,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    assert chk.returncode == 0, chk.stderr or chk.stdout
        else:
            assert not models_sha_file.exists()


def test_release_builds_and_publishes_once():
    """A published release is the only publish trigger, and each asset has one uploader."""
    workflow = _load_release_workflow()
    # PyYAML reads the `on:` key as True.
    triggers = workflow.get("on", workflow.get(True))
    assert "push" not in triggers, "tag pushes would build and publish a second time"
    assert triggers["release"] == {"types": ["published"]}

    uploads = _steps_using(
        workflow["jobs"]["publish"]["steps"], "softprops/action-gh-release"
    )
    models = [s for s in uploads if "smart-autosorter-models.zip" in s["with"]["files"]]
    assert len(models) == 1
    assert models[0].get("if") == "matrix.os_name == 'Linux'"
    model_files = {
        line.strip() for line in models[0]["with"]["files"].splitlines() if line.strip()
    }
    assert model_files == {
        "dist/smart-autosorter-models.zip",
        "dist/smart-autosorter-models.zip.sha256",
        "dist/smart-autosorter-models.zip.sbom.json",
    }


def test_release_workflow_pe_dependency_verification():
    """Verify that .github/workflows/release.yml verifies PE binary dependencies on Windows before archiving."""
    workflow = _load_release_workflow()
    build_steps = workflow["jobs"]["build-binaries"]["steps"]

    verify_steps = [
        s for s in build_steps if s.get("name") == "Verify PE binary dependencies"
    ]
    assert len(verify_steps) == 1, (
        "Missing 'Verify PE binary dependencies' step in build-binaries job in release.yml"
    )

    verify_step = verify_steps[0]
    assert verify_step.get("if") == "runner.os == 'Windows'"
    assert "uv run python scripts/verify_pe_dependencies.py" in verify_step.get(
        "run", ""
    )

    step_names = [s.get("name") for s in build_steps]
    build_idx = step_names.index("Build executable")
    verify_idx = step_names.index("Verify PE binary dependencies")
    archive_win_idx = step_names.index("Package as Archive (Windows)")

    assert build_idx < verify_idx < archive_win_idx, (
        f"Step order invalid: Build ({build_idx}) must precede Verify ({verify_idx}), "
        f"which must precede Windows Archive ({archive_win_idx})"
    )

    # Ensure verification strictly precedes all Windows archive packaging steps
    for idx, step in enumerate(build_steps):
        if (
            "archive" in step.get("name", "").lower()
            and step.get("if") == "runner.os == 'Windows'"
        ):
            assert verify_idx < idx, (
                f"PE verification must run before archive step '{step.get('name')}'"
            )


def test_release_workflow_pull_request_paths_include_manifests():
    """Verify pull_request.paths triggers dry-run builds when dependency manifests or packaging files change."""
    workflow = _load_release_workflow()
    triggers = workflow.get("on", workflow.get(True))
    pr_trigger = triggers.get("pull_request", {})
    assert pr_trigger.get("branches") == ["main"]

    paths = set(pr_trigger.get("paths", []))
    expected_paths = {
        ".github/workflows/release.yml",
        "scripts/build.py",
        "smart-autosorter.spec",
        "scripts/verify_pe_dependencies.py",
        "pyproject.toml",
        "uv.lock",
    }
    assert expected_paths.issubset(paths), (
        f"Missing expected pull_request.paths in release.yml: {sorted(expected_paths - paths)}"
    )


def test_release_workflow_concurrency_cancels_only_pull_requests():
    """Verify top-level concurrency cancels superseded PR builds while letting published releases finish."""
    workflow = _load_release_workflow()
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "Missing top-level concurrency in release.yml"
    assert (
        concurrency.get("group")
        == "release-${{ github.event.pull_request.number || github.event.release.tag_name || github.run_id }}"
    )
    assert (
        concurrency.get("cancel-in-progress")
        == "${{ github.event_name == 'pull_request' }}"
    )


def test_release_workflow_smoke_test_before_archiving():
    """Verify build-binaries runs --smoke-test across all OSes before packaging release archives."""
    workflow = _load_release_workflow()
    build_job = workflow["jobs"]["build-binaries"]
    build_steps = build_job["steps"]

    smoke_steps = [
        s
        for s in build_steps
        if s.get("name") == "Verify compiled executable (Smoke Test)"
    ]
    assert len(smoke_steps) == 1, (
        "Missing 'Verify compiled executable (Smoke Test)' step in build-binaries job in release.yml"
    )

    smoke_step = smoke_steps[0]
    assert "if" not in smoke_step, (
        "Smoke test step must run on Windows, Linux, and macOS without an OS filter"
    )
    assert smoke_step.get("shell") == "python"

    keyring_backend = (smoke_step.get("env") or {}).get("PYTHON_KEYRING_BACKEND") or (
        build_job.get("env") or {}
    ).get("PYTHON_KEYRING_BACKEND")
    assert keyring_backend == "keyring.backends.fail.Keyring"

    run_script = smoke_step.get("run", "")
    assert "smart-autosorter" in run_script
    assert "--smoke-test" in run_script
    assert "smoke_test_error.txt" in run_script
    assert "sys.exit(" in run_script

    step_names = [s.get("name") for s in build_steps]
    build_idx = step_names.index("Build executable")
    pe_verify_idx = step_names.index("Verify PE binary dependencies")
    smoke_idx = step_names.index("Verify compiled executable (Smoke Test)")
    archive_win_idx = step_names.index("Package as Archive (Windows)")
    archive_unix_idx = step_names.index("Package as Archive (Unix)")

    assert build_idx < pe_verify_idx < smoke_idx < archive_win_idx
    assert smoke_idx < archive_unix_idx

    for idx, step in enumerate(build_steps):
        if "archive" in step.get("name", "").lower():
            assert smoke_idx < idx, (
                f"Smoke test must run before archive step '{step.get('name')}'"
            )


def test_release_workflow_builds_with_cpu_flag():
    """Verify release.yml syncs frozen ml+build dependencies and runs scripts/build.py --cpu."""
    workflow = _load_release_workflow()
    build_steps = workflow["jobs"]["build-binaries"]["steps"]

    install_steps = [s for s in build_steps if s.get("name") == "Install dependencies"]
    assert len(install_steps) == 1
    assert "uv sync --frozen --extra ml --group build" in install_steps[0].get(
        "run", ""
    )

    exec_build_steps = [s for s in build_steps if s.get("name") == "Build executable"]
    assert len(exec_build_steps) == 1
    build_cmd = exec_build_steps[0].get("run", "").strip()
    assert "uv run python scripts/build.py --cpu" in build_cmd


def test_pyproject_and_uv_lock_route_cpu_pytorch_sources():
    """Verify pyproject.toml and uv.lock route Linux/Windows torch and torchvision to pytorch-cpu while keeping macOS on PyPI."""
    import tomllib

    with open("pyproject.toml", "rb") as f:
        pyproject = tomllib.load(f)

    uv_cfg = pyproject.get("tool", {}).get("uv", {})
    assert "torchvision" in uv_cfg.get("override-dependencies", [])

    indexes = uv_cfg.get("index", [])
    pytorch_cpu_indexes = [idx for idx in indexes if idx.get("name") == "pytorch-cpu"]
    assert len(pytorch_cpu_indexes) == 1
    assert pytorch_cpu_indexes[0].get("url") == "https://download.pytorch.org/whl/cpu"
    assert pytorch_cpu_indexes[0].get("explicit") is True

    sources = uv_cfg.get("sources", {})
    for pkg_name in ("torch", "torchvision"):
        pkg_sources = sources.get(pkg_name, [])
        assert isinstance(pkg_sources, list) and len(pkg_sources) == 1
        entry = pkg_sources[0]
        assert entry.get("index") == "pytorch-cpu"
        marker = entry.get("marker", "")
        assert "sys_platform == 'linux'" in marker
        assert "sys_platform == 'win32'" in marker
        assert "darwin" not in marker

    with open("uv.lock", "rb") as f:
        lock_data = tomllib.load(f)

    packages = lock_data.get("package", [])
    pkg_names = {pkg["name"] for pkg in packages}
    gpu_packages = {
        name
        for name in pkg_names
        if name == "triton" or name.startswith(("nvidia-", "cuda-"))
    }
    assert not gpu_packages, (
        f"Unexpected GPU packages in uv.lock: {sorted(gpu_packages)}"
    )

    for pkg_name in ("torch", "torchvision"):
        entries = [pkg for pkg in packages if pkg["name"] == pkg_name]
        cpu_entries = [
            pkg
            for pkg in entries
            if pkg.get("source", {}).get("registry")
            == "https://download.pytorch.org/whl/cpu"
        ]
        pypi_entries = [
            pkg
            for pkg in entries
            if pkg.get("source", {}).get("registry") == "https://pypi.org/simple"
        ]
        assert len(cpu_entries) == 1, f"Expected pytorch-cpu entry for {pkg_name}"
        assert "+cpu" in cpu_entries[0]["version"]
        assert len(pypi_entries) == 1, f"Expected macOS PyPI entry for {pkg_name}"
        for wheel in pypi_entries[0].get("wheels", []):
            url = wheel.get("url", "")
            assert "macosx" in url, (
                f"Expected only macOS wheels in PyPI {pkg_name} entry, got: {url}"
            )


def test_release_workflow_gates_pr_builds_on_packaging_changes():
    """Verify check-packaging-changes gates build-binaries on PRs while preserving release/dispatch runs."""
    workflow = _load_release_workflow()
    triggers = workflow.get("on", workflow.get(True))
    pr_paths = set(triggers["pull_request"]["paths"])
    assert "pyproject.toml" in pr_paths
    assert "uv.lock" in pr_paths
    assert "scripts/check_release_changes.py" in pr_paths

    jobs = workflow["jobs"]
    assert "check-packaging-changes" in jobs
    gate_job = jobs["check-packaging-changes"]
    assert gate_job.get("if") == "github.event_name == 'pull_request'"
    assert "permissions" not in gate_job
    assert gate_job.get("outputs") == {
        "should_build": "${{ steps.check.outputs.should_build }}"
    }

    gate_steps = gate_job.get("steps", [])
    eval_step = next((s for s in gate_steps if s.get("id") == "check"), None)
    assert eval_step is not None
    assert "scripts/check_release_changes.py" in eval_step.get("run", "")

    build_job = jobs["build-binaries"]
    assert build_job.get("needs") == "check-packaging-changes"
    build_if = str(build_job.get("if", ""))
    assert "!cancelled()" in build_if
    assert "github.event_name != 'pull_request'" in build_if
    assert "needs.check-packaging-changes.outputs.should_build == 'true'" in build_if
    assert "needs.check-packaging-changes.result == 'failure'" in build_if


def test_release_workflow_model_weights_cache_excludes_pyproject_toml():
    """Verify build-binaries model-weights cache hashes uv.lock and scripts/build.py without pyproject.toml or restore-keys."""
    workflow = _load_release_workflow()
    build_steps = workflow["jobs"]["build-binaries"]["steps"]
    cache_steps = _steps_using(build_steps, "actions/cache")
    model_cache = next(
        (
            s
            for s in cache_steps
            if str((s.get("with") or {}).get("key", "")).startswith("model-weights-")
        ),
        None,
    )
    assert model_cache is not None, "Missing model-weights cache step in build-binaries"
    cache_with = model_cache["with"]
    key = cache_with["key"]
    assert "'uv.lock'" in key
    assert "'scripts/build.py'" in key
    assert "pyproject.toml" not in key
    assert "restore-keys" not in cache_with


def test_check_release_changes_skips_tool_only_pyproject_and_builds_packaging_edits(
    tmp_path,
):
    """Verify tool-only [tool.*] pyproject.toml edits skip build-binaries while runtime/build/lockfile edits trigger it."""
    import subprocess
    import tomllib
    from pathlib import Path

    from scripts.check_release_changes import (
        evaluate_git_range,
        main,
        pyproject_changes_affect_packaging,
        should_run_release_build,
    )

    base_pyproject = Path("pyproject.toml").read_text(encoding="utf-8")

    # Tool-only edits in lint/type/test/coverage tables do NOT affect packaging
    tool_only_edits = [
        base_pyproject.replace("line-length = 88", "line-length = 100"),
        base_pyproject.replace("error-on-warning = true", "error-on-warning = false"),
        base_pyproject.replace(
            'include = ["app", "scripts", ".agents", "sandbox_cli.py"]',
            'include = ["app", "scripts", "tests", ".agents", "sandbox_cli.py"]',
        ),
        base_pyproject.replace("timeout = 360", "timeout = 400"),
        base_pyproject.replace("show_missing = true", "show_missing = false"),
        base_pyproject.replace(
            'known_first_party = ["app", "scripts"]',
            'known_first_party = ["app", "scripts", "tests"]',
        ),
        base_pyproject + "\n[tool.mypy]\nstrict = true\n",
        base_pyproject.replace(
            "[tool.sortify.ty-warning-ceilings]\n",
            '[tool.sortify.ty-warning-ceilings]\n"tests/test_tui.py" = 1\n',
        ),
        base_pyproject.replace('"app/core/mover.py" = 74', '"app/core/mover.py" = 76'),
    ]
    for edited in tool_only_edits:
        assert edited != base_pyproject
        tomllib.loads(edited)
        assert pyproject_changes_affect_packaging(base_pyproject, edited) is False
        assert (
            should_run_release_build(
                ["pyproject.toml", "tests/test_ci_workflow.py"],
                base_pyproject=base_pyproject,
                head_pyproject=edited,
            )
            is False
        )

    # Packaging, runtime, build-system, uv source, unknown [tool.*], and lockfile edits DO trigger build-binaries
    packaging_edits = [
        base_pyproject.replace(
            'name = "smart-autosorter"', 'name = "smart-autosorter-2"'
        ),
        base_pyproject.replace('"watchdog>=6.0.0"', '"watchdog>=6.0.1"'),
        base_pyproject.replace('"easyocr>=1.7.0"', '"easyocr>=1.7.2"'),
        base_pyproject.replace('"pyinstaller>=6.12.0"', '"pyinstaller>=6.13.0"'),
        base_pyproject.replace(
            'override-dependencies = ["torchvision"]',
            'override-dependencies = ["torchvision>=0.20.0"]',
        ),
        base_pyproject + "\n[tool.pyinstaller]\nstrip = true\n",
        base_pyproject + '\n[tool.sortify.release]\nbundle = "full"\n',
    ]
    for edited in packaging_edits:
        assert edited != base_pyproject
        tomllib.loads(edited)
        assert pyproject_changes_affect_packaging(base_pyproject, edited) is True
        assert (
            should_run_release_build(
                ["pyproject.toml"],
                base_pyproject=base_pyproject,
                head_pyproject=edited,
            )
            is True
        )

    assert (
        should_run_release_build(
            ["pyproject.toml", "uv.lock"],
            base_pyproject=base_pyproject,
            head_pyproject=base_pyproject.replace(
                "line-length = 88", "line-length = 100"
            ),
        )
        is True
    )
    assert pyproject_changes_affect_packaging(base_pyproject, "invalid = [toml") is True
    assert pyproject_changes_affect_packaging(None, base_pyproject) is True

    # End-to-end git range + CLI verification in a real temporary git repo
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "--quiet", "-b", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
    )
    (repo_dir / "pyproject.toml").write_text(base_pyproject, encoding="utf-8")
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "base"], cwd=repo_dir, check=True)
    base_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()

    # Commit 1: tool-only [tool.ruff] + [tool.sortify.ty-warning-ceilings] edit
    (repo_dir / "pyproject.toml").write_text(
        base_pyproject.replace("line-length = 88", "line-length = 99").replace(
            '"app/config.py" = 1', '"app/config.py" = 0'
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "chore: tweak ruff"],
        cwd=repo_dir,
        check=True,
    )
    tool_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()

    gh_out = tmp_path / "github_output.txt"
    rc = main(
        [
            "--base-sha",
            base_sha,
            "--head-sha",
            tool_sha,
            "--repo-dir",
            str(repo_dir),
            "--github-output",
            str(gh_out),
        ]
    )
    assert rc == 0
    assert gh_out.read_text(encoding="utf-8").strip() == "should_build=false"

    # Commit 2: runtime dependency edit in [project]
    (repo_dir / "pyproject.toml").write_text(
        base_pyproject.replace(
            'requires-python = ">=3.12,<4"', 'requires-python = ">=3.12,<3.14"'
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "build: constrain python"],
        cwd=repo_dir,
        check=True,
    )
    pkg_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()

    assert evaluate_git_range(base_sha, pkg_sha, repo_dir=repo_dir) is True
    # Unknown/missing git SHA fails closed
    assert evaluate_git_range("deadbeef", pkg_sha, repo_dir=repo_dir) is True
