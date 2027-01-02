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

    # 1. Least privilege: workflow defaults to empty permissions; validation, build, and verification jobs get read-only.
    assert workflow.get("permissions") == {}
    assert "validate-release" in jobs
    assert "build-binaries" in jobs
    assert "publish" in jobs
    assert "verify-release-assets" in jobs
    assert jobs["validate-release"].get("permissions") == {"contents": "read"}
    assert jobs["build-binaries"].get("permissions") == {"contents": "read"}
    assert jobs["verify-release-assets"].get("permissions") == {"contents": "read"}
    assert jobs["verify-release-assets"].get("needs") == ["validate-release", "publish"]
    publish = jobs["publish"]
    assert publish.get("permissions") == {
        "contents": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert publish.get("needs") == ["validate-release", "build-binaries"]
    publish_if = str(publish.get("if", ""))
    assert "!cancelled()" in publish_if
    assert "needs.validate-release.result == 'success'" in publish_if
    assert "needs.build-binaries.result == 'success'" in publish_if
    assert "github.event_name == 'release'" in publish_if
    assert "github.event_name == 'workflow_dispatch'" in publish_if
    assert "inputs.release_tag != ''" in publish_if

    triggers = workflow.get("on", workflow.get(True))
    dispatch_inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
    release_tag_input = dispatch_inputs.get("release_tag") or {}
    assert release_tag_input.get("required") is False
    assert release_tag_input.get("default") == ""
    assert release_tag_input.get("type") == "string"

    build_steps = jobs["build-binaries"].get("steps", [])
    checkouts = _steps_using(build_steps, "actions/checkout")
    assert checkouts and all(
        s.get("with", {}).get("persist-credentials") is False for s in checkouts
    )
    assert (
        (checkouts[0].get("with") or {}).get("ref")
        == "${{ needs.validate-release.outputs.release_tag != '' && format('refs/tags/{0}', needs.validate-release.outputs.release_tag) || '' }}"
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

    # 3. Build provenance attestation step check (gated on matching tag ref OIDC context)
    provenance_steps = _steps_using(publish_steps, "actions/attest-build-provenance")
    assert len(provenance_steps) == 2, (
        "Expected actions/attest-build-provenance steps for both binary archives and model weights in release.yml"
    )
    binary_prov_steps = [
        s
        for s in provenance_steps
        if s.get("with", {}).get("subject-path") == "dist/${{ matrix.artifact_name }}"
    ]
    assert len(binary_prov_steps) == 1
    assert (
        binary_prov_steps[0].get("if")
        == "needs.validate-release.outputs.attest_enabled == 'true'"
    )

    model_prov_steps = [
        s
        for s in provenance_steps
        if s.get("with", {}).get("subject-path") == "dist/smart-autosorter-models.zip"
    ]
    assert len(model_prov_steps) == 1, (
        "Missing actions/attest-build-provenance step for model weights in release.yml"
    )
    assert (
        model_prov_steps[0].get("if")
        == "matrix.os_name == 'Linux' && needs.validate-release.outputs.attest_enabled == 'true'"
    )

    # 4. SBOM attestation step check (gated on matching tag ref OIDC context)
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
    assert (
        binary_attest_steps[0].get("if")
        == "needs.validate-release.outputs.attest_enabled == 'true'"
    )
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
    assert (
        model_attest_steps[0].get("if")
        == "matrix.os_name == 'Linux' && needs.validate-release.outputs.attest_enabled == 'true'"
    )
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
    assert len(release_steps) == 2, (
        "Expected softprops/action-gh-release steps for both binary archives and model weights in release.yml"
    )
    for release_step in release_steps:
        assert (release_step.get("with") or {}).get("tag_name") == (
            "${{ needs.validate-release.outputs.release_tag }}"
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
    """Verify pull_request.paths covers packaging manifests without triggering on doc edits."""
    from pathlib import Path

    from scripts.check_release_changes import (
        BUNDLED_ASSET_GLOBS,
        RELEASE_PACKAGING_GLOBS,
        RELEASE_PACKAGING_PATHS,
    )

    workflow = _load_release_workflow()
    triggers = workflow.get("on", workflow.get(True))
    pr_trigger = triggers.get("pull_request", {})
    assert pr_trigger.get("branches") == ["main"]

    raw_paths = pr_trigger.get("paths", [])
    assert len(raw_paths) == len(set(raw_paths)), (
        "Duplicate entries in release.yml pull_request.paths"
    )
    paths = set(raw_paths)
    expected_paths = (
        RELEASE_PACKAGING_PATHS | set(RELEASE_PACKAGING_GLOBS) | {"pyproject.toml"}
    )
    assert paths == expected_paths, (
        "release.yml pull_request.paths drifted from check_release_changes.py: "
        f"missing={sorted(expected_paths - paths)}, extra={sorted(paths - expected_paths)}"
    )
    assert paths.isdisjoint(set(BUNDLED_ASSET_GLOBS)), (
        "release.yml pull_request.paths must exclude doc/diagram globs so doc edits do not trigger Check Packaging Changes"
    )
    for rel_path in sorted(RELEASE_PACKAGING_PATHS):
        assert Path(rel_path).is_file(), (
            f"RELEASE_PACKAGING_PATHS entry missing on disk: {rel_path}"
        )

    from scripts.check_release_changes import should_run_release_build

    assert should_run_release_build(
        [".github/actions/setup-python-uv/action.yml"],
        file_statuses={".github/actions/setup-python-uv/action.yml": "M"},
    )


def test_pyproject_tool_tables_are_explicitly_classified():
    """Verify every [tool.*] and [tool.sortify.*] table in pyproject.toml belongs to a packaging or non-packaging set."""
    import tomllib
    from pathlib import Path

    from scripts.check_release_changes import (
        NON_PACKAGING_SORTIFY_SUBTABLES,
        NON_PACKAGING_TOOL_TABLES,
        PACKAGING_SORTIFY_SUBTABLES,
        PACKAGING_TOOL_TABLES,
    )

    assert PACKAGING_TOOL_TABLES.isdisjoint(NON_PACKAGING_TOOL_TABLES)
    assert PACKAGING_SORTIFY_SUBTABLES.isdisjoint(NON_PACKAGING_SORTIFY_SUBTABLES)

    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    tool_tables = pyproject.get("tool", {})
    assert isinstance(tool_tables, dict) and tool_tables

    classified_tools = PACKAGING_TOOL_TABLES | NON_PACKAGING_TOOL_TABLES
    top_level_tools = set(tool_tables.keys()) - {"sortify"}
    unclassified_tools = top_level_tools - classified_tools
    assert not unclassified_tools, (
        "Unclassified [tool.*] tables in pyproject.toml (add to PACKAGING_TOOL_TABLES or "
        f"NON_PACKAGING_TOOL_TABLES in scripts/check_release_changes.py): {sorted(unclassified_tools)}"
    )

    sortify_tables = tool_tables.get("sortify", {})
    assert isinstance(sortify_tables, dict)
    classified_sortify = PACKAGING_SORTIFY_SUBTABLES | NON_PACKAGING_SORTIFY_SUBTABLES
    unclassified_sortify = set(sortify_tables.keys()) - classified_sortify
    assert not unclassified_sortify, (
        "Unclassified [tool.sortify.*] sub-tables in pyproject.toml (add to "
        "PACKAGING_SORTIFY_SUBTABLES or NON_PACKAGING_SORTIFY_SUBTABLES in "
        f"scripts/check_release_changes.py): {sorted(unclassified_sortify)}"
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


def test_release_workflow_matrix_fail_fast_scoped_to_pull_requests() -> None:
    """Verify build-binaries fails fast only on pull_request while publish keeps fail-fast disabled."""
    workflow = _load_release_workflow()
    jobs = workflow["jobs"]

    build_strategy = jobs["build-binaries"].get("strategy") or {}
    assert (
        build_strategy.get("fail-fast") == "${{ github.event_name == 'pull_request' }}"
    )

    publish_strategy = jobs["publish"].get("strategy") or {}
    assert publish_strategy.get("fail-fast") is False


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
    assert "shell" not in smoke_step

    keyring_backend = (smoke_step.get("env") or {}).get("PYTHON_KEYRING_BACKEND") or (
        build_job.get("env") or {}
    ).get("PYTHON_KEYRING_BACKEND")
    assert keyring_backend == "keyring.backends.fail.Keyring"
    assert (smoke_step.get("env") or {}).get("CPU_BUILD") == "1"

    run_script = smoke_step.get("run", "").strip()
    assert run_script == "python scripts/verify_compiled_executable.py"

    # Verify cross-workflow parity with ci.yml
    from pathlib import Path

    ci_workflow = yaml.safe_load(
        Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    ci_lite_job = ci_workflow["jobs"]["build-lite-executable"]
    if isinstance(ci_lite_job.get("uses"), str) and ci_lite_job["uses"].startswith(
        "./.github/workflows/"
    ):
        reusable_lite_wf = yaml.safe_load(
            Path(ci_lite_job["uses"].removeprefix("./")).read_text(encoding="utf-8")
        )
        ci_lite_steps = next(iter(reusable_lite_wf["jobs"].values()))["steps"]
    else:
        ci_lite_steps = ci_lite_job["steps"]
    ci_smoke_step = next(
        s
        for s in ci_lite_steps
        if s.get("name") == "Verify compiled executable (Smoke Test)"
    )
    assert ci_smoke_step.get("run", "").strip() == run_script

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
    build_job = workflow["jobs"]["build-binaries"]
    assert (build_job.get("env") or {}).get("UV_NO_SYNC") == "1"
    build_steps = build_job["steps"]

    setup_steps = [
        s for s in build_steps if s.get("uses") == "./.github/actions/setup-python-uv"
    ]
    assert len(setup_steps) == 1
    setup_with = setup_steps[0].get("with") or {}
    assert setup_with.get("cache-suffix") == "ml-build"
    assert setup_with.get("sync-args") == "--extra ml --group build"
    assert not any("uv sync" in s.get("run", "") for s in build_steps)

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
    assert triggers["pull_request"].get("types") == [
        "opened",
        "synchronize",
        "reopened",
        "closed",
    ]
    pr_paths = set(triggers["pull_request"]["paths"])
    assert "pyproject.toml" in pr_paths
    assert "uv.lock" in pr_paths
    assert "scripts/check_release_changes.py" in pr_paths

    jobs = workflow["jobs"]
    assert "check-packaging-changes" in jobs
    gate_job = jobs["check-packaging-changes"]
    assert (
        gate_job.get("if")
        == "github.event_name == 'pull_request' && github.event.action != 'closed'"
    )
    assert gate_job.get("permissions") == {"contents": "read"}
    assert gate_job.get("outputs") == {
        "should_build": "${{ steps.check.outputs.should_build }}"
    }

    gate_steps = gate_job.get("steps", [])
    eval_step = next((s for s in gate_steps if s.get("id") == "check"), None)
    assert eval_step is not None
    assert "scripts/check_release_changes.py" in eval_step.get("run", "")

    build_job = jobs["build-binaries"]
    assert build_job.get("needs") == ["check-packaging-changes", "validate-release"]
    build_if = str(build_job.get("if", ""))
    assert "!cancelled()" in build_if
    assert "github.event_name == 'pull_request'" in build_if
    assert "needs.check-packaging-changes.outputs.should_build == 'true'" in build_if
    assert "needs.check-packaging-changes.result == 'failure'" in build_if
    assert "needs.validate-release.result == 'success'" in build_if


def _normalize_needs(raw_needs: object) -> list[str]:
    if raw_needs is None:
        return []
    if isinstance(raw_needs, str):
        return [raw_needs]
    if isinstance(raw_needs, list):
        return [str(item) for item in raw_needs]
    raise TypeError(f"Unsupported needs value: {raw_needs!r}")


def _evaluate_gha_expression(
    expr: str,
    *,
    event_name: str,
    event_action: str = "",
    inputs: dict[str, str],
    needs_results: dict[str, str],
    needs_outputs: dict[str, dict[str, str]],
    ancestor_results: dict[str, str],
    cancelled: bool,
) -> bool:
    """Evaluate a GitHub Actions job `if` expression with status-check semantics."""
    import re

    stripped = expr.strip()
    if stripped.startswith("${{") and stripped.endswith("}}"):
        stripped = stripped[3:-2].strip()

    token_re = re.compile(
        r"\s*(?:(&&|\|\||==|!=|[()!])|'([^']*)'|([A-Za-z_][A-Za-z0-9_.-]*))"
    )
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(stripped):
        match = token_re.match(stripped, pos)
        if not match:
            raise ValueError(f"Unexpected token at {pos} in expression: {stripped!r}")
        op, string_lit, ident = match.groups()
        if op is not None:
            tokens.append(("OP", op))
        elif string_lit is not None:
            tokens.append(("STR", string_lit))
        elif ident is not None:
            tokens.append(("IDENT", ident))
        pos = match.end()

    idx = 0

    def peek() -> tuple[str, str] | None:
        return tokens[idx] if idx < len(tokens) else None

    def consume(expected: str | None = None) -> tuple[str, str]:
        nonlocal idx
        tok = tokens[idx]
        if expected is not None and tok[1] != expected:
            raise ValueError(f"Expected {expected!r}, got {tok!r} in {stripped!r}")
        idx += 1
        return tok

    def _status_success() -> bool:
        if cancelled:
            return False
        return all(res == "success" for res in ancestor_results.values())

    def _status_failure() -> bool:
        if cancelled:
            return False
        return any(res == "failure" for res in ancestor_results.values())

    def parse_or() -> object:
        val = parse_and()
        while (tok := peek()) is not None and tok == ("OP", "||"):
            consume("||")
            rhs = parse_and()
            val = bool(val) or bool(rhs)
        return val

    def parse_and() -> object:
        val = parse_eq()
        while (tok := peek()) is not None and tok == ("OP", "&&"):
            consume("&&")
            rhs = parse_eq()
            val = bool(val) and bool(rhs)
        return val

    def parse_eq() -> object:
        val = parse_unary()
        while (tok := peek()) is not None and tok[0] == "OP" and tok[1] in {"==", "!="}:
            op = consume()[1]
            rhs = parse_unary()
            val = (val == rhs) if op == "==" else (val != rhs)
        return val

    def parse_unary() -> object:
        if (tok := peek()) is not None and tok == ("OP", "!"):
            consume("!")
            return not bool(parse_unary())
        return parse_primary()

    def parse_primary() -> object:
        tok = consume()
        if tok == ("OP", "("):
            val = parse_or()
            consume(")")
            return val
        if tok[0] == "STR":
            return tok[1]
        if tok[0] == "IDENT":
            name = tok[1]
            if peek() == ("OP", "("):
                consume("(")
                consume(")")
                if name == "always":
                    return True
                if name == "cancelled":
                    return cancelled
                if name == "success":
                    return _status_success()
                if name == "failure":
                    return _status_failure()
                raise ValueError(f"Unsupported function call: {name}()")
            if name == "true":
                return True
            if name == "false":
                return False
            if name == "github.event_name":
                return event_name
            if name == "github.event.action":
                return event_action
            if name.startswith("inputs."):
                return inputs.get(name.removeprefix("inputs."), "")
            if name.startswith("needs."):
                parts = name.split(".")
                if len(parts) == 3 and parts[2] == "result":
                    return needs_results.get(parts[1], "")
                if len(parts) == 4 and parts[2] == "outputs":
                    return needs_outputs.get(parts[1], {}).get(parts[3], "")
            raise ValueError(f"Unsupported identifier: {name!r}")
        raise ValueError(f"Unexpected token: {tok!r}")

    result = parse_or()
    if idx != len(tokens):
        raise ValueError(f"Trailing tokens in expression: {tokens[idx:]!r}")
    return bool(result)


def _simulate_workflow_graph(
    workflow: dict[str, object],
    *,
    event_name: str,
    event_action: str = "",
    inputs: dict[str, str] | None = None,
    job_outcomes: dict[str, str] | None = None,
    job_outputs: dict[str, dict[str, str]] | None = None,
    cancelled: bool = False,
    cancelled_before: set[str] | None = None,
) -> dict[str, str]:
    """Simulate GitHub Actions job scheduling including transitive-skip rules.

    Per GitHub Actions workflow syntax:
    - A job without an explicit status check function (`always()`, `success()`,
      `failure()`, `cancelled()`) in its `if:` expression has an implicit
      `success()` prefix.
    - `success()` is true only when the run is not cancelled and every job in
      the current job's transitive `needs` ancestry finished with `success`
      (not `failure`, `cancelled`, or `skipped`).
    """
    import re

    status_fn_re = re.compile(r"\b(?:always|success|failure|cancelled)\s*\(\s*\)")
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)

    resolved_inputs = dict(inputs or {})
    outcomes = dict(job_outcomes or {})
    outputs = dict(job_outputs or {})
    cancel_points = set(cancelled_before or ())

    # Topological order of jobs based on `needs`.
    deps_map = {
        job_id: _normalize_needs(job_cfg.get("needs"))
        for job_id, job_cfg in jobs.items()
    }
    ordered: list[str] = []
    visited: set[str] = set()

    def _visit(jid: str) -> None:
        if jid in visited:
            return
        for dep in deps_map[jid]:
            _visit(dep)
        visited.add(jid)
        ordered.append(jid)

    for jid in jobs:
        _visit(jid)

    def _transitive_ancestors(jid: str) -> set[str]:
        ancestors: set[str] = set()
        stack = list(deps_map[jid])
        while stack:
            cur = stack.pop()
            if cur not in ancestors:
                ancestors.add(cur)
                stack.extend(deps_map[cur])
        return ancestors

    results: dict[str, str] = {}
    is_cancelled = cancelled
    for job_id in ordered:
        if job_id in cancel_points:
            is_cancelled = True
        job_cfg = jobs[job_id]
        raw_if = job_cfg.get("if")
        ancestors = _transitive_ancestors(job_id)
        ancestor_results = {anc: results[anc] for anc in ancestors}
        direct_results = {dep: results[dep] for dep in deps_map[job_id]}
        direct_outputs = {
            dep: (outputs.get(dep, {}) if results[dep] == "success" else {})
            for dep in deps_map[job_id]
        }

        if raw_if is None:
            effective_if = "success()"
        else:
            raw_if_str = str(raw_if).strip()
            inner = (
                raw_if_str[3:-2].strip()
                if raw_if_str.startswith("${{") and raw_if_str.endswith("}}")
                else raw_if_str
            )
            if status_fn_re.search(inner):
                effective_if = inner
            else:
                effective_if = f"success() && ({inner})"

        should_run = _evaluate_gha_expression(
            effective_if,
            event_name=event_name,
            event_action=event_action,
            inputs=resolved_inputs,
            needs_results=direct_results,
            needs_outputs=direct_outputs,
            ancestor_results=ancestor_results,
            cancelled=is_cancelled,
        )
        if not should_run:
            results[job_id] = "skipped"
        else:
            results[job_id] = outcomes.get(job_id, "success")

    return results


def test_release_workflow_publish_transitive_skip_graph():
    """Simulate GitHub Actions transitive-skip rules across release, dispatch, and PR events."""
    import copy

    workflow = _load_release_workflow()

    # 1. Published release: check-packaging-changes is skipped, validate-release & build-binaries succeed -> publish and verify-release-assets MUST run.
    assert _simulate_workflow_graph(workflow, event_name="release") == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "success",
        "verify-release-assets": "success",
    }

    # 1b. Published release where validate-release fails -> build-binaries, publish, and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        job_outcomes={"validate-release": "failure"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "failure",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 2. Published release where build-binaries fails -> publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        job_outcomes={"build-binaries": "failure"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "failure",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 2b. Published release where build-binaries is skipped -> publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        job_outcomes={"build-binaries": "skipped"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 2c. Published release where publish fails -> verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        job_outcomes={"publish": "failure"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "failure",
        "verify-release-assets": "skipped",
    }

    # 3. Cancelled release run -> publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        cancelled=True,
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "skipped",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 3b. Release cancelled mid-run after build-binaries succeeded -> !cancelled() alone MUST skip publish and verify-release-assets.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        cancelled_before={"publish"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 3c. Release cancelled mid-run after publish succeeded -> !cancelled() MUST skip verify-release-assets.
    assert _simulate_workflow_graph(
        workflow,
        event_name="release",
        cancelled_before={"verify-release-assets"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "success",
        "verify-release-assets": "skipped",
    }

    # 4. Manual backfill dispatch with release_tag -> publish and verify-release-assets MUST run after validate-release and build-binaries succeed.
    assert _simulate_workflow_graph(
        workflow,
        event_name="workflow_dispatch",
        inputs={"release_tag": "v0.1.0"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "success",
        "verify-release-assets": "success",
    }

    # 4b. Manual backfill dispatch where validate-release fails -> build-binaries, publish, and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="workflow_dispatch",
        inputs={"release_tag": "v0.1.99"},
        job_outcomes={"validate-release": "failure"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "failure",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 5. Manual backfill dispatch where build-binaries fails -> publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="workflow_dispatch",
        inputs={"release_tag": "v0.1.0"},
        job_outcomes={"build-binaries": "failure"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "failure",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 5b. Manual backfill dispatch cancelled mid-run after build-binaries succeeded -> publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="workflow_dispatch",
        inputs={"release_tag": "v0.1.0"},
        cancelled_before={"publish"},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 6. Manual dry-run dispatch with empty release_tag -> validate-release skipped, build runs, publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="workflow_dispatch",
        inputs={"release_tag": ""},
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "skipped",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 7. Pull request with packaging changes -> validate-release skipped, build runs, publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="pull_request",
        job_outputs={"check-packaging-changes": {"should_build": "true"}},
    ) == {
        "check-packaging-changes": "success",
        "validate-release": "skipped",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 8. Pull request without packaging changes -> validate-release, build, publish, and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="pull_request",
        job_outputs={"check-packaging-changes": {"should_build": "false"}},
    ) == {
        "check-packaging-changes": "success",
        "validate-release": "skipped",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 9. Pull request where check-packaging-changes fails (fail-closed) -> build runs, publish and verify-release-assets MUST be skipped.
    assert _simulate_workflow_graph(
        workflow,
        event_name="pull_request",
        job_outcomes={"check-packaging-changes": "failure"},
    ) == {
        "check-packaging-changes": "failure",
        "validate-release": "skipped",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 9b. Closed pull request -> all jobs MUST be skipped at zero runner cost.
    assert _simulate_workflow_graph(
        workflow,
        event_name="pull_request",
        event_action="closed",
    ) == {
        "check-packaging-changes": "skipped",
        "validate-release": "skipped",
        "build-binaries": "skipped",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 10. Regression proof: omitting a status check function on publish reproduces the silent transitive skip.
    broken_workflow = copy.deepcopy(workflow)
    broken_workflow["jobs"]["publish"]["if"] = "github.event_name == 'release'"
    assert _simulate_workflow_graph(broken_workflow, event_name="release") == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "skipped",
        "verify-release-assets": "skipped",
    }

    # 10b. Regression proof: omitting a status check function on verify-release-assets reproduces transitive skip.
    broken_verify_workflow = copy.deepcopy(workflow)
    broken_verify_workflow["jobs"]["verify-release-assets"]["if"] = (
        "github.event_name == 'release'"
    )
    assert _simulate_workflow_graph(broken_verify_workflow, event_name="release") == {
        "check-packaging-changes": "skipped",
        "validate-release": "success",
        "build-binaries": "success",
        "publish": "success",
        "verify-release-assets": "skipped",
    }


def test_release_workflow_verify_release_assets_job_contract():
    """Verify verify-release-assets enforces read-only permissions, SHA pinning, transitive-skip guard, and env-var safety."""
    import re

    full_sha_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    workflow = _load_release_workflow()
    verify_job = workflow["jobs"]["verify-release-assets"]

    assert verify_job.get("runs-on") == "ubuntu-latest"
    assert verify_job.get("timeout-minutes") == 5
    assert verify_job.get("permissions") == {"contents": "read"}
    assert verify_job.get("needs") == ["validate-release", "publish"]

    verify_if = str(verify_job.get("if", ""))
    assert "!cancelled()" in verify_if
    assert "needs.validate-release.result == 'success'" in verify_if
    assert "needs.publish.result == 'success'" in verify_if
    assert "github.event_name == 'release'" in verify_if
    assert "github.event_name == 'workflow_dispatch'" in verify_if
    assert "inputs.release_tag != ''" in verify_if

    steps = verify_job.get("steps") or []
    assert not _steps_using(steps, "actions/checkout"), (
        "verify-release-assets does not need to check out repository code"
    )
    assert not _steps_using(steps, "actions/setup-python"), (
        "verify-release-assets uses the runner Python via shell: python and must not invoke actions/setup-python without actions/checkout"
    )
    for step in steps:
        if "uses" in step:
            assert full_sha_re.match(step["uses"]), (
                f"verify-release-assets action must be pinned to 40-char SHA, got {step['uses']!r}"
            )
        if "run" in step:
            assert "${{" not in step["run"], (
                f"verify-release-assets step {step.get('name')!r} must pass expressions via env:, not inline run:"
            )

    verify_step = next(
        (s for s in steps if "gh" in s.get("run", "") and "assets" in s.get("run", "")),
        None,
    )
    assert verify_step is not None
    assert verify_step.get("shell") == "python"
    verify_env = verify_step.get("env") or {}
    assert (
        verify_env.get("RELEASE_TAG")
        == "${{ needs.validate-release.outputs.release_tag }}"
    )
    assert verify_env.get("REPO") == "${{ github.repository }}"
    assert verify_env.get("GH_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"


def test_release_workflow_verify_release_assets_script(tmp_path):
    """Verify verify-release-assets checks all 12 assets for presence and non-zero size and writes GITHUB_STEP_SUMMARY."""
    import json
    import stat
    import subprocess
    import sys

    workflow = _load_release_workflow()
    verify_steps = workflow["jobs"]["verify-release-assets"]["steps"]
    verify_step = next(
        s
        for s in verify_steps
        if "gh" in s.get("run", "") and "assets" in s.get("run", "")
    )
    script = verify_step["run"]

    expected_assets = [
        "smart-autosorter-Windows.zip",
        "smart-autosorter-Windows.zip.sha256",
        "smart-autosorter-Windows.zip.sbom.json",
        "smart-autosorter-Linux.tar.gz",
        "smart-autosorter-Linux.tar.gz.sha256",
        "smart-autosorter-Linux.tar.gz.sbom.json",
        "smart-autosorter-macOS.tar.gz",
        "smart-autosorter-macOS.tar.gz.sha256",
        "smart-autosorter-macOS.tar.gz.sbom.json",
        "smart-autosorter-models.zip",
        "smart-autosorter-models.zip.sha256",
        "smart-autosorter-models.zip.sbom.json",
    ]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if os.environ.get('FAKE_GH_FAIL') == '1':\n"
        "    print('release not found', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print(os.environ['FAKE_ASSETS_JSON'])\n",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)
    fake_gh_cmd = bin_dir / "gh.cmd"
    if sys.platform == "win32":
        fake_gh_cmd.write_text(
            f'@echo off\n"{sys.executable}" "{fake_gh}" %*\n',
            encoding="utf-8",
            newline="\r\n",
        )

    def _run_verify(assets_payload, *, fail_gh=False):
        summary_file = tmp_path / "step_summary.md"
        summary_file.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["RELEASE_TAG"] = "v0.1.0"
        env["REPO"] = "fderuiter/sortify"
        env["GH_TOKEN"] = "test-token"
        env["GITHUB_STEP_SUMMARY"] = str(summary_file)
        env["FAKE_GH_FAIL"] = "1" if fail_gh else "0"
        env["FAKE_ASSETS_JSON"] = json.dumps(assets_payload)
        if sys.platform == "win32":
            pathext = env.get("PATHEXT", "")
            pathext_entries = [ext.upper() for ext in pathext.split(os.pathsep) if ext]
            if ".CMD" not in pathext_entries:
                env["PATHEXT"] = f".CMD{os.pathsep}{pathext}" if pathext else ".CMD"
            windows_wrapper = (
                "import shutil, subprocess, sys\n"
                "_orig_run = subprocess.run\n"
                "_fallback_gh = sys.argv[1]\n"
                "def _patched_run(args, *p, **kw):\n"
                "    if isinstance(args, (list, tuple)) and args and args[0] == 'gh':\n"
                "        resolved = shutil.which('gh') or _fallback_gh\n"
                "        args = [resolved, *args[1:]]\n"
                "    return _orig_run(args, *p, **kw)\n"
                "subprocess.run = _patched_run\n"
                "exec(compile(sys.argv[2], '<verify-release-assets>', 'exec'), {'__name__': '__main__'})\n"
            )
            cmd = [sys.executable, "-c", windows_wrapper, str(fake_gh_cmd), script]
        else:
            cmd = [sys.executable, "-c", script]
        res = subprocess.run(
            cmd,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return res, summary_file.read_text(encoding="utf-8")

    # 1. All 12 assets present with non-zero sizes -> passes and writes summary table
    full_payload = {
        "assets": [
            {"name": name, "size": 1024 + idx}
            for idx, name in enumerate(expected_assets)
        ]
    }
    res, summary = _run_verify(full_payload)
    assert res.returncode == 0, res.stderr or res.stdout
    for name in expected_assets:
        assert f"| `{name}` | OK |" in summary

    # 2. Missing assets -> fails explicitly listing missing asset names and updates summary
    missing_names = {
        "smart-autosorter-macOS.tar.gz",
        "smart-autosorter-models.zip.sbom.json",
    }
    partial_payload = {
        "assets": [
            {"name": name, "size": 2048}
            for name in expected_assets
            if name not in missing_names
        ]
    }
    res, summary = _run_verify(partial_payload)
    assert res.returncode != 0
    for name in missing_names:
        assert name in res.stderr
        assert f"| `{name}` | Missing | 0 |" in summary

    # 3. Zero-byte asset -> fails explicitly listing empty asset name and updates summary
    zero_payload = {
        "assets": [
            {
                "name": name,
                "size": 0 if name == "smart-autosorter-Windows.zip.sha256" else 512,
            }
            for name in expected_assets
        ]
    }
    res, summary = _run_verify(zero_payload)
    assert res.returncode != 0
    assert "smart-autosorter-Windows.zip.sha256" in res.stderr
    assert "| `smart-autosorter-Windows.zip.sha256` | Empty (0 bytes) | 0 |" in summary

    # 4. gh CLI failure -> fails explicitly
    res, _ = _run_verify({}, fail_gh=True)
    assert res.returncode != 0
    assert "release not found" in res.stderr


def test_release_workflow_validate_release_job_contract():
    """Verify validate-release enforces read-only permissions, safe env passing, tag/release checks, and summary notice."""
    import re

    full_sha_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    workflow = _load_release_workflow()
    validate_job = workflow["jobs"]["validate-release"]

    assert validate_job.get("runs-on") == "ubuntu-latest"
    assert validate_job.get("timeout-minutes") == 5
    assert validate_job.get("permissions") == {"contents": "read"}
    validate_if = str(validate_job.get("if", ""))
    assert "github.event_name == 'release'" in validate_if
    assert "github.event_name == 'workflow_dispatch'" in validate_if
    assert "inputs.release_tag != ''" in validate_if
    assert validate_job.get("outputs") == {
        "release_tag": "${{ steps.resolve.outputs.release_tag }}",
        "attest_enabled": "${{ steps.resolve.outputs.attest_enabled }}",
    }

    steps = validate_job.get("steps") or []
    for step in steps:
        if "uses" in step:
            assert full_sha_re.match(step["uses"]), (
                f"validate-release action must be pinned to 40-char SHA, got {step['uses']!r}"
            )
        if "run" in step:
            assert "${{" not in step["run"], (
                f"validate-release step {step.get('name')!r} must pass expressions via env:, not inline run:"
            )

    resolve_step = next((s for s in steps if s.get("id") == "resolve"), None)
    assert resolve_step is not None
    resolve_env = resolve_step.get("env") or {}
    assert resolve_env.get("EVENT_NAME") == "${{ github.event_name }}"
    assert (
        resolve_env.get("RELEASE_EVENT_TAG") == "${{ github.event.release.tag_name }}"
    )
    assert resolve_env.get("INPUT_RELEASE_TAG") == "${{ inputs.release_tag }}"
    assert resolve_env.get("GITHUB_REF_VALUE") == "${{ github.ref }}"
    assert resolve_env.get("REPO") == "${{ github.repository }}"
    assert resolve_env.get("GH_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"
    resolve_run = resolve_step.get("run", "")
    assert "git/ref/tags/" in resolve_run
    assert "gh release view" in resolve_run

    checkout_steps = _steps_using(steps, "actions/checkout@")
    assert len(checkout_steps) == 1
    checkout_with = checkout_steps[0].get("with") or {}
    assert checkout_with.get("persist-credentials") is False
    assert (
        checkout_with.get("ref") == "refs/tags/${{ steps.resolve.outputs.release_tag }}"
    )

    setup_py_steps = _steps_using(steps, "actions/setup-python@")
    assert len(setup_py_steps) == 1
    setup_py_with = setup_py_steps[0].get("with") or {}
    assert setup_py_with.get("python-version-file") == ".python-version"
    assert "python-version" not in setup_py_with

    version_step = next(
        (s for s in steps if "pyproject.toml" in s.get("run", "")),
        None,
    )
    assert version_step is not None
    assert version_step.get("shell") == "python"
    assert (version_step.get("env") or {}).get(
        "RELEASE_TAG"
    ) == "${{ steps.resolve.outputs.release_tag }}"

    notice_step = next(
        (s for s in steps if "GITHUB_STEP_SUMMARY" in s.get("run", "")),
        None,
    )
    assert notice_step is not None
    assert notice_step.get("if") == "steps.resolve.outputs.attest_enabled != 'true'"
    assert "SLSA" in notice_step.get("run", "")
    assert "SBOM" in notice_step.get("run", "")

    assert (
        steps.index(resolve_step)
        < steps.index(checkout_steps[0])
        < steps.index(setup_py_steps[0])
        < steps.index(version_step)
        < steps.index(notice_step)
    )


def test_release_workflow_version_parity_script(tmp_path):
    """Verify validate-release tag-to-version check accepts matching tags and rejects mismatches."""
    import subprocess
    import sys

    workflow = _load_release_workflow()
    validate_steps = workflow["jobs"]["validate-release"]["steps"]
    version_step = next(
        s for s in validate_steps if "pyproject.toml" in s.get("run", "")
    )
    script = version_step["run"]

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "smart-autosorter"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    for valid_tag in ("v0.1.0", "0.1.0"):
        env = os.environ.copy()
        env["RELEASE_TAG"] = valid_tag
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout

    for invalid_tag in ("", "v0.1.1", "v0.2.0", "vv0.1.0", "main", "release-0.1.0"):
        env = os.environ.copy()
        env["RELEASE_TAG"] = invalid_tag
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"Expected failure for invalid tag {invalid_tag!r}"

    # Missing [project].version must also fail
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "smart-autosorter"\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["RELEASE_TAG"] = "v0.1.0"
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0


def test_release_workflow_resolve_script_and_attestation_gating(tmp_path):
    """Verify validate-release resolves tags, validates backfill targets, gates attestations, and writes cross-ref notice."""
    import shutil
    import stat
    import subprocess
    import sys

    bash_bin = shutil.which("bash")
    if not bash_bin:
        return

    workflow = _load_release_workflow()
    validate_steps = workflow["jobs"]["validate-release"]["steps"]
    resolve_step = next(s for s in validate_steps if s.get("id") == "resolve")
    notice_step = next(
        s for s in validate_steps if "GITHUB_STEP_SUMMARY" in s.get("run", "")
    )
    resolve_script = resolve_step["run"]
    notice_script = notice_step["run"]

    # Create a fake `gh` executable in a temporary bin directory
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "existing_tags = set(filter(None, os.environ.get('FAKE_TAGS', '').split(',')))\n"
        "existing_releases = set(filter(None, os.environ.get('FAKE_RELEASES', '').split(',')))\n"
        "if args[:1] == ['api']:\n"
        "    endpoint = args[1]\n"
        "    prefix = 'repos/fderuiter/sortify/git/ref/tags/'\n"
        "    if not endpoint.startswith(prefix):\n"
        "        sys.exit(1)\n"
        "    tag = endpoint[len(prefix):]\n"
        "    if tag in existing_tags:\n"
        "        print(f'refs/tags/{tag}')\n"
        "        sys.exit(0)\n"
        "    # Simulate GitHub prefix-match returning empty string under --jq object check\n"
        "    if any(t.startswith(tag) for t in existing_tags):\n"
        "        print('')\n"
        "        sys.exit(0)\n"
        "    sys.exit(1)\n"
        "if args[:2] == ['release', 'view']:\n"
        "    tag = args[2]\n"
        "    if tag in existing_releases:\n"
        "        print('{\"tagName\": \"' + tag + '\"}')\n"
        "        sys.exit(0)\n"
        "    sys.exit(1)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    def _run_resolve(
        *,
        event_name: str,
        release_event_tag: str = "",
        input_release_tag: str = "",
        github_ref: str = "refs/heads/main",
        fake_tags: str = "v0.1.0",
        fake_releases: str = "v0.1.0",
    ):
        gh_output = tmp_path / "github_output.txt"
        gh_output.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["EVENT_NAME"] = event_name
        env["RELEASE_EVENT_TAG"] = release_event_tag
        env["INPUT_RELEASE_TAG"] = input_release_tag
        env["GITHUB_REF_VALUE"] = github_ref
        env["REPO"] = "fderuiter/sortify"
        env["GH_TOKEN"] = "test-token"
        env["GITHUB_OUTPUT"] = str(gh_output)
        env["FAKE_TAGS"] = fake_tags
        env["FAKE_RELEASES"] = fake_releases
        res = subprocess.run(
            [bash_bin, "-c", resolve_script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        outputs = dict(
            line.split("=", 1)
            for line in gh_output.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        return res, outputs

    # 1. Published release -> attest_enabled=true
    res, outputs = _run_resolve(
        event_name="release",
        release_event_tag="v0.1.0",
        github_ref="refs/tags/v0.1.0",
        fake_tags="",
        fake_releases="",
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert outputs == {"release_tag": "v0.1.0", "attest_enabled": "true"}

    # 2. Manual backfill dispatched from matching tag ref -> attest_enabled=true
    res, outputs = _run_resolve(
        event_name="workflow_dispatch",
        input_release_tag="v0.1.0",
        github_ref="refs/tags/v0.1.0",
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert outputs == {"release_tag": "v0.1.0", "attest_enabled": "true"}

    # 3. Manual backfill dispatched from main branch -> attest_enabled=false
    res, outputs = _run_resolve(
        event_name="workflow_dispatch",
        input_release_tag="v0.1.0",
        github_ref="refs/heads/main",
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert outputs == {"release_tag": "v0.1.0", "attest_enabled": "false"}

    # 4. Manual backfill with mistyped tag or branch name -> fails fast
    for bad_tag in (
        "v0.1.99",
        "main",
        "v0.1",
        "../v0.1.0",
        "-v0.1.0",
        "v0.1.0;id",
        "   ",
    ):
        res, _ = _run_resolve(
            event_name="workflow_dispatch",
            input_release_tag=bad_tag,
            github_ref="refs/heads/main",
        )
        assert res.returncode != 0, (
            f"Expected failure for invalid backfill tag {bad_tag!r}"
        )

    # 5. Manual backfill with existing Git tag but no GitHub Release -> fails fast
    res, _ = _run_resolve(
        event_name="workflow_dispatch",
        input_release_tag="v0.1.0",
        github_ref="refs/heads/main",
        fake_tags="v0.1.0",
        fake_releases="",
    )
    assert res.returncode != 0
    assert "No existing GitHub Release" in res.stderr

    # 6. Cross-ref backfill summary notice step writes clear instructions to GITHUB_STEP_SUMMARY
    summary_file = tmp_path / "step_summary.md"
    summary_file.write_text("", encoding="utf-8")
    env = os.environ.copy()
    env["RELEASE_TAG"] = "v0.1.0"
    env["GITHUB_REF_VALUE"] = "refs/heads/main"
    env["GITHUB_STEP_SUMMARY"] = str(summary_file)
    notice_res = subprocess.run(
        [bash_bin, "-c", notice_script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert notice_res.returncode == 0, notice_res.stderr or notice_res.stdout
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "refs/heads/main" in summary_text
    assert "refs/tags/v0.1.0" in summary_text
    assert "SLSA" in summary_text
    assert "SBOM" in summary_text


def test_release_workflow_model_weights_cache_excludes_pyproject_toml():
    """Verify build-binaries model-weights cache hashes app/core/hashes_registry.py and scripts/build.py without unrelated files or restore-keys."""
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
    assert key.startswith("model-weights-${{ runner.os }}-")
    assert "'app/core/hashes_registry.py'" in key
    assert "'scripts/build.py'" in key
    assert "uv.lock" not in key
    assert "offline_bundle/**" not in key
    assert "scripts/prompt_manifest.py" not in key
    assert ".github/AGENTS/manifest.json" not in key
    assert "pyproject.toml" not in key
    assert "restore-keys" not in cache_with


def test_check_release_changes_skips_tool_only_pyproject_and_builds_packaging_edits(
    tmp_path,
):
    """Verify tool-only [tool.*] pyproject.toml and in-place doc edits skip build-binaries while packaging/asset structure edits trigger it."""
    import subprocess
    import tomllib
    from pathlib import Path

    from scripts.check_release_changes import (
        RELEASE_PACKAGING_PATHS,
        _parse_name_status,
        evaluate_git_range,
        is_bundled_asset_path,
        main,
        pyproject_changes_affect_packaging,
        should_run_release_build,
    )

    base_pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    ruff_ceilings = tomllib.loads(base_pyproject)["tool"]["sortify"][
        "ruff-exception-ceilings"
    ]
    if ruff_ceilings:
        sample_path, sample_rules = next(iter(ruff_ceilings.items()))
        sample_rule, sample_ceiling = next(iter(sample_rules.items()))
        ruff_ceiling_edit = base_pyproject.replace(
            f'"{sample_path}" = {{ {sample_rule} = {sample_ceiling}',
            f'"{sample_path}" = {{ {sample_rule} = {sample_ceiling + 1}',
            1,
        )
        ruff_ceiling_removal_edit = "\n".join(
            line
            for line in base_pyproject.splitlines()
            if not line.startswith(f'"{sample_path}" = ')
        ) + ("\n" if base_pyproject.endswith("\n") else "")
    else:
        ruff_ceiling_edit = base_pyproject.replace(
            "[tool.sortify.ruff-exception-ceilings]\n",
            '[tool.sortify.ruff-exception-ceilings]\n"app/ui/example.py" = { BLE001 = 1 }\n',
        )
        ruff_ceiling_removal_edit = base_pyproject.replace(
            "[tool.ruff.lint.per-file-ignores]\n",
            '[tool.ruff.lint.per-file-ignores]\n"app/ui/example.py" = ["BLE001"]\n',
        )

    # Tool-only edits in lint/type/test/coverage/ratchet tables do NOT affect packaging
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
            'known_first_party = ["app", "scripts", "sandbox_cli"]',
            'known_first_party = ["app", "scripts", "sandbox_cli", "tests"]',
        ),
        base_pyproject + "\n[tool.mypy]\nstrict = true\n",
        base_pyproject.replace(
            "[tool.sortify.ty-warning-ceilings]\n",
            '[tool.sortify.ty-warning-ceilings]\n"tests/test_tui.py" = 1\n',
        ),
        base_pyproject.replace(
            "[tool.sortify.broad-suppress-ceilings]\n",
            '[tool.sortify.broad-suppress-ceilings]\n"app/ui/example.py" = 1\n',
        ),
        base_pyproject.replace('"app/core/mover.py" = 74', '"app/core/mover.py" = 76'),
        ruff_ceiling_edit,
        ruff_ceiling_removal_edit,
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

    # Packaging, runtime, build-system, hatch, uv source, unknown [tool.*], and lockfile edits DO trigger build-binaries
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
        base_pyproject.replace(
            'packages = ["app"]',
            'packages = ["app", "scripts"]',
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

    # Every tracked packaging input triggers build-binaries even when modified in place
    for packaging_path in sorted(RELEASE_PACKAGING_PATHS):
        assert (
            should_run_release_build(
                [packaging_path],
                file_statuses={packaging_path: "M"},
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

    # Custom glob matching covers root docs/*.md, nested docs/**/*.md, and direct diagram SVGs
    assert is_bundled_asset_path("docs/user_guide.md") is True
    assert is_bundled_asset_path("docs/adr/0001-record.md") is True
    assert is_bundled_asset_path("docs/a/b/c.md") is True
    assert is_bundled_asset_path("docs/assets/diagrams/core_architecture.svg") is True
    assert is_bundled_asset_path("docs/assets/diagrams/nested/diagram.svg") is False
    assert is_bundled_asset_path("docs/assets/diagrams/core_architecture.mmd") is False
    assert is_bundled_asset_path("README.md") is False

    # Bundled asset status handling: in-place edits ("M") skip, A/D/R* and missing statuses fail closed
    in_place_assets = [
        "docs/user_guide.md",
        "docs/adr/0001-record.md",
        "docs/assets/diagrams/core_architecture.svg",
    ]
    assert (
        should_run_release_build(
            in_place_assets,
            file_statuses=dict.fromkeys(in_place_assets, "M"),
        )
        is False
    )
    for asset_path in in_place_assets:
        assert should_run_release_build([asset_path]) is True
        assert should_run_release_build([asset_path], file_statuses={}) is True
        for status_code in ("A", "D", "R100", "R085", "C100", "T"):
            assert (
                should_run_release_build(
                    [asset_path],
                    file_statuses={asset_path: status_code},
                )
                is True
            )

    # Renames into or out of bundled asset globs trigger build-binaries
    assert (
        should_run_release_build(
            ["docs/old_guide.md", "notes/old_guide.txt"],
            file_statuses={
                "docs/old_guide.md": "R100",
                "notes/old_guide.txt": "R100",
            },
        )
        is True
    )
    assert (
        should_run_release_build(
            ["notes/draft.txt", "docs/adr/0099-new.md"],
            file_statuses={
                "notes/draft.txt": "R100",
                "docs/adr/0099-new.md": "R100",
            },
        )
        is True
    )
    assert _parse_name_status("malformed-line-without-tab\n") is None
    assert _parse_name_status("R100\tonly_one_path.md\n") is None

    # End-to-end git range + CLI verification in a real temporary git repo
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "--quiet", "-b", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
    )
    (repo_dir / "pyproject.toml").write_text(base_pyproject, encoding="utf-8")
    (repo_dir / "docs" / "adr").mkdir(parents=True)
    (repo_dir / "docs" / "assets" / "diagrams").mkdir(parents=True)
    (repo_dir / "docs" / "user_guide.md").write_text(
        "# User Guide\n\nInitial content matching sufficient length for rename detection.\n",
        encoding="utf-8",
    )
    (repo_dir / "docs" / "adr" / "0001-init.md").write_text(
        "# ADR 0001\n\nArchitecture decision record content for testing.\n",
        encoding="utf-8",
    )
    (repo_dir / "docs" / "assets" / "diagrams" / "arch.svg").write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'><text>v1</text></svg>\n",
        encoding="utf-8",
    )
    (repo_dir / "app").mkdir()
    (repo_dir / "app" / "frozen_runtime.py").write_text(
        "def prepare_frozen_windows_runtime():\n    return None\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "base"], cwd=repo_dir, check=True)
    base_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()

    # Commit 1: Ruff ceiling drop + in-place root doc, nested ADR doc, and diagram SVG edit
    (repo_dir / "pyproject.toml").write_text(
        base_pyproject.replace("line-length = 88", "line-length = 99").replace(
            '"app/ui/tui.py" = 67', '"app/ui/tui.py" = 64'
        ),
        encoding="utf-8",
    )
    (repo_dir / "docs" / "user_guide.md").write_text(
        "# User Guide\n\nUpdated in-place guide content without adding or removing files.\n",
        encoding="utf-8",
    )
    (repo_dir / "docs" / "adr" / "0001-init.md").write_text(
        "# ADR 0001\n\nUpdated nested ADR markdown content in place.\n",
        encoding="utf-8",
    )
    (repo_dir / "docs" / "assets" / "diagrams" / "arch.svg").write_text(
        "<svg xmlns='http://www.w3.org/2000/svg'><text>v2</text></svg>\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "chore: drop ruff ceiling and update docs"],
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

    # Branch A: adding a bundled doc triggers build-binaries
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "add-doc", tool_sha],
        cwd=repo_dir,
        check=True,
    )
    (repo_dir / "docs" / "new_guide.md").write_text("# New Guide\n", encoding="utf-8")
    subprocess.run(["git", "add", "docs/new_guide.md"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "docs: add new bundled doc"],
        cwd=repo_dir,
        check=True,
    )
    add_doc_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()
    assert evaluate_git_range(base_sha, add_doc_sha, repo_dir=repo_dir) is True

    # Branch B: renaming a bundled doc out of docs/ triggers build-binaries
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "rename-doc", tool_sha],
        cwd=repo_dir,
        check=True,
    )
    (repo_dir / "archive").mkdir()
    subprocess.run(
        ["git", "mv", "docs/adr/0001-init.md", "archive/0001-init.txt"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "docs: archive adr outside docs"],
        cwd=repo_dir,
        check=True,
    )
    rename_doc_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()
    assert evaluate_git_range(base_sha, rename_doc_sha, repo_dir=repo_dir) is True

    # Branch C: deleting a bundled diagram SVG triggers build-binaries
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "delete-svg", tool_sha],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(
        ["git", "rm", "--quiet", "docs/assets/diagrams/arch.svg"],
        cwd=repo_dir,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "docs: remove diagram svg"],
        cwd=repo_dir,
        check=True,
    )
    delete_svg_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()
    assert evaluate_git_range(base_sha, delete_svg_sha, repo_dir=repo_dir) is True

    # Branch D: editing a packaging helper triggers build-binaries
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "edit-helper", tool_sha],
        cwd=repo_dir,
        check=True,
    )
    (repo_dir / "app" / "frozen_runtime.py").write_text(
        "def prepare_frozen_windows_runtime():\n    return True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "app/frozen_runtime.py"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "fix: update frozen runtime"],
        cwd=repo_dir,
        check=True,
    )
    helper_sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True
    ).strip()
    assert evaluate_git_range(base_sha, helper_sha, repo_dir=repo_dir) is True

    # Branch E: runtime dependency edit in [project] triggers build-binaries
    subprocess.run(
        ["git", "checkout", "--quiet", "-b", "edit-runtime", tool_sha],
        cwd=repo_dir,
        check=True,
    )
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


def _load_pypi_workflow():
    workflow_path = os.path.join(".github", "workflows", "pypi.yml")
    assert os.path.exists(workflow_path), f"Workflow file missing: {workflow_path}"
    with open(workflow_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_pypi_workflow_triggers_permissions_pinning_and_oidc_isolation():
    """Verify .github/workflows/pypi.yml isolates read-only wheel builds from OIDC PyPI publishing."""
    import re

    full_sha_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    workflow = _load_pypi_workflow()

    # Triggers: published releases, PR packaging dry-runs, and manual dispatch (no push)
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert "push" not in triggers
    assert triggers.get("release") == {"types": ["published"]}
    assert "workflow_dispatch" in triggers
    pr_trigger = triggers.get("pull_request") or {}
    assert pr_trigger.get("types") == ["opened", "synchronize", "reopened", "closed"]
    assert pr_trigger.get("branches") == ["main"]
    pr_paths = set(pr_trigger.get("paths") or [])
    for required_path in (
        ".github/actions/setup-python-uv/**",
        ".github/workflows/pypi.yml",
        "CHANGELOG.md",
        "hatch_build.py",
        "scripts/validate_changelog.py",
        "pyproject.toml",
        "uv.lock",
    ):
        assert required_path in pr_paths

    # Top-level least privilege and PR-only cancellation concurrency
    assert workflow.get("permissions") == {}
    concurrency = workflow.get("concurrency") or {}
    assert (
        concurrency.get("group")
        == "pypi-${{ github.event.pull_request.number || github.event.release.tag_name || github.run_id }}"
    )
    assert (
        concurrency.get("cancel-in-progress")
        == "${{ github.event_name == 'pull_request' }}"
    )

    jobs = workflow.get("jobs") or {}
    assert set(jobs) == {
        "build-pypi",
        "publish-pypi",
        "attest-pypi",
        "upload-pypi-release-assets",
    }

    # 1. Read-only build-pypi job
    build_job = jobs["build-pypi"]
    assert build_job.get("if") == "github.event.action != 'closed'"
    assert build_job.get("runs-on") == "ubuntu-latest"
    assert build_job.get("timeout-minutes") == 15
    assert build_job.get("permissions") == {"contents": "read"}
    assert (build_job.get("env") or {}).get("UV_NO_SYNC") == "1"

    build_steps = build_job.get("steps") or []
    checkout_steps = _steps_using(build_steps, "actions/checkout@")
    assert len(checkout_steps) == 1
    assert full_sha_re.match(checkout_steps[0]["uses"])
    assert (checkout_steps[0].get("with") or {}).get("persist-credentials") is False

    setup_steps = [
        s for s in build_steps if s.get("uses") == "./.github/actions/setup-python-uv"
    ]
    assert len(setup_steps) == 1
    setup_with = setup_steps[0].get("with") or {}
    assert setup_with.get("cache-suffix") == "pypi-build"
    assert "sync-args" not in setup_with
    assert not any("uv sync" in s.get("run", "") for s in build_steps)
    assert not any("uv run" in s.get("run", "") for s in build_steps)

    tag_step = next(
        (
            s
            for s in build_steps
            if "tag" in s.get("name", "").lower()
            and "pyproject.toml" in s.get("run", "")
        ),
        None,
    )
    assert tag_step is not None
    assert tag_step.get("if") == "github.event_name == 'release'"
    assert tag_step.get("shell") == "python"
    assert (tag_step.get("env") or {}).get(
        "RELEASE_TAG"
    ) == "${{ github.event.release.tag_name }}"

    build_step = next(
        (s for s in build_steps if "uv build" in s.get("run", "")),
        None,
    )
    assert build_step is not None

    validate_metadata_step = next(
        (
            s
            for s in build_steps
            if "METADATA" in s.get("run", "") and "PKG-INFO" in s.get("run", "")
        ),
        None,
    )
    assert validate_metadata_step is not None
    assert validate_metadata_step.get("shell") == "python"
    assert "${{" not in validate_metadata_step.get("run", "")

    validate_notes_step = next(
        (
            s
            for s in build_steps
            if "scripts/validate_release_notes.py" in s.get("run", "")
        ),
        None,
    )
    assert validate_notes_step is not None
    validate_notes_run = validate_notes_step.get("run", "")
    assert "python scripts/validate_release_notes.py" in validate_notes_run
    assert "uv run" not in validate_notes_run
    assert (
        build_steps.index(tag_step)
        < build_steps.index(validate_notes_step)
        < build_steps.index(build_step)
    )

    validate_changelog_step = next(
        (s for s in build_steps if "scripts/validate_changelog.py" in s.get("run", "")),
        None,
    )
    assert validate_changelog_step is not None
    validate_changelog_run = validate_changelog_step.get("run", "")
    assert "python scripts/validate_changelog.py" in validate_changelog_run
    assert "uv run" not in validate_changelog_run
    assert (
        build_steps.index(tag_step)
        < build_steps.index(validate_changelog_step)
        < build_steps.index(build_step)
    )

    smoke_step = next(
        (
            s
            for s in build_steps
            if "smoke" in s.get("name", "").lower() and "uv venv" in s.get("run", "")
        ),
        None,
    )
    assert smoke_step is not None
    assert (smoke_step.get("env") or {}).get(
        "PYTHON_KEYRING_BACKEND"
    ) == "keyring.backends.fail.Keyring"
    smoke_run = smoke_step.get("run", "")
    assert "dist/*.whl" in smoke_run
    assert "dist/*.tar.gz" in smoke_run
    assert smoke_run.count("uv venv ") >= 2, (
        "build-pypi must create separate clean virtual environments for wheel and sdist smoke tests"
    )
    assert smoke_run.count("uv pip install ") >= 2, (
        "build-pypi must install both wheel and sdist distributions"
    )
    assert '"$wheel_path"' in smoke_run
    assert '"$sdist_path"' in smoke_run
    assert smoke_run.count("smart-autosorter") >= 2
    assert smoke_run.count("sortify") >= 2
    assert smoke_run.count("--help") >= 4
    assert smoke_run.count("sys.prefix") >= 2

    upload_steps = _steps_using(build_steps, "actions/upload-artifact@")
    assert len(upload_steps) == 2
    for upload_step in upload_steps:
        assert full_sha_re.match(upload_step["uses"])
        upload_with = upload_step.get("with") or {}
        assert upload_with.get("if-no-files-found") == "error"
        assert upload_with.get("retention-days") == 7

    dist_upload = next(
        (s for s in upload_steps if (s.get("with") or {}).get("name") == "pypi-dist"),
        None,
    )
    assert dist_upload is not None
    assert str((dist_upload.get("with") or {}).get("path", "")).rstrip("/") == "dist"

    supply_chain_upload = next(
        (
            s
            for s in upload_steps
            if (s.get("with") or {}).get("name") == "pypi-supply-chain"
        ),
        None,
    )
    assert supply_chain_upload is not None
    assert (
        str((supply_chain_upload.get("with") or {}).get("path", "")).rstrip("/")
        == "pypi-supply-chain"
    )

    assert (
        build_steps.index(checkout_steps[0])
        < build_steps.index(setup_steps[0])
        < build_steps.index(tag_step)
        < build_steps.index(build_step)
        < build_steps.index(validate_metadata_step)
        < build_steps.index(smoke_step)
        < build_steps.index(dist_upload)
        < build_steps.index(supply_chain_upload)
    )

    # 2. Isolated OIDC publish-pypi job
    publish_job = jobs["publish-pypi"]
    assert publish_job.get("runs-on") == "ubuntu-latest"
    assert publish_job.get("timeout-minutes") == 15
    assert publish_job.get("needs") == ["build-pypi"]
    assert publish_job.get("if") == "github.event_name == 'release'"
    assert publish_job.get("permissions") == {"id-token": "write"}

    env_cfg = publish_job.get("environment")
    if isinstance(env_cfg, dict):
        assert env_cfg.get("name") == "pypi"
    else:
        assert env_cfg == "pypi"

    publish_steps = publish_job.get("steps") or []
    forbidden_uses = (
        "actions/checkout",
        "astral-sh/setup-uv",
        "actions/setup-python",
        "./.github/actions/setup-python-uv",
    )
    for step in publish_steps:
        uses = step.get("uses", "")
        assert not any(action in uses for action in forbidden_uses), (
            f"publish-pypi must not check out repo or install toolchains, found {uses!r}"
        )
        assert not (step.get("run") or "").strip(), (
            f"publish-pypi must not execute shell commands, found {step.get('run')!r}"
        )
        assert full_sha_re.match(uses), (
            f"publish-pypi action must be pinned to 40-char SHA, got {uses!r}"
        )

    download_steps = _steps_using(publish_steps, "actions/download-artifact@")
    assert len(download_steps) == 1
    assert (download_steps[0].get("with") or {}).get("name") == "pypi-dist"
    assert (
        str((download_steps[0].get("with") or {}).get("path", "")).rstrip("/") == "dist"
    )

    pypi_steps = _steps_using(publish_steps, "pypa/gh-action-pypi-publish@")
    assert len(pypi_steps) == 1
    assert (
        str((pypi_steps[0].get("with") or {}).get("packages-dir", "")).rstrip("/")
        == "dist"
    )
    assert publish_steps.index(download_steps[0]) < publish_steps.index(pypi_steps[0])

    # 3. Isolated attest-pypi job (gated on publish-pypi and pypi environment)
    attest_job = jobs["attest-pypi"]
    assert attest_job.get("runs-on") == "ubuntu-latest"
    assert attest_job.get("timeout-minutes") == 15
    assert attest_job.get("needs") == ["publish-pypi"]
    assert attest_job.get("if") == "success() && github.event_name == 'release'"
    attest_env_cfg = attest_job.get("environment")
    if isinstance(attest_env_cfg, dict):
        assert attest_env_cfg.get("name") == "pypi"
    else:
        assert attest_env_cfg == "pypi"
    assert attest_job.get("permissions") == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }

    attest_steps = attest_job.get("steps") or []
    for step in attest_steps:
        uses = step.get("uses", "")
        assert not any(action in uses for action in forbidden_uses), (
            f"attest-pypi must not check out repo or install toolchains, found {uses!r}"
        )
        assert not (step.get("run") or "").strip(), (
            f"attest-pypi must not execute shell commands, found {step.get('run')!r}"
        )
        assert full_sha_re.match(uses), (
            f"attest-pypi action must be pinned to 40-char SHA, got {uses!r}"
        )

    # 4. Isolated upload-pypi-release-assets job (contents: write only, no OIDC/attestation perms)
    upload_assets_job = jobs["upload-pypi-release-assets"]
    assert upload_assets_job.get("runs-on") == "ubuntu-latest"
    assert upload_assets_job.get("timeout-minutes") == 15
    assert upload_assets_job.get("needs") == ["attest-pypi"]
    assert upload_assets_job.get("if") == "success() && github.event_name == 'release'"
    assert upload_assets_job.get("permissions") == {"contents": "write"}

    upload_assets_steps = upload_assets_job.get("steps") or []
    for step in upload_assets_steps:
        uses = step.get("uses", "")
        assert not any(action in uses for action in forbidden_uses), (
            f"upload-pypi-release-assets must not check out repo or install toolchains, found {uses!r}"
        )
        assert not (step.get("run") or "").strip(), (
            f"upload-pypi-release-assets must not execute shell commands, found {step.get('run')!r}"
        )
        assert full_sha_re.match(uses), (
            f"upload-pypi-release-assets action must be pinned to 40-char SHA, got {uses!r}"
        )

    upload_assets_downloads = _steps_using(
        upload_assets_steps, "actions/download-artifact@"
    )
    assert len(upload_assets_downloads) == 1
    assert (upload_assets_downloads[0].get("with") or {}).get(
        "name"
    ) == "pypi-supply-chain"
    assert (
        str((upload_assets_downloads[0].get("with") or {}).get("path", "")).rstrip("/")
        == "pypi-supply-chain"
    )

    gh_release_steps = _steps_using(upload_assets_steps, "softprops/action-gh-release@")
    assert len(gh_release_steps) == 1
    gh_release_with = gh_release_steps[0].get("with") or {}
    assert gh_release_with.get("tag_name") == "${{ github.event.release.tag_name }}"
    release_files = {
        line.strip()
        for line in str(gh_release_with.get("files", "")).splitlines()
        if line.strip()
    }
    assert release_files == {
        "pypi-supply-chain/pypi-SHA256SUMS.txt",
        "pypi-supply-chain/pypi.sbom.cdx.json",
    }
    assert upload_assets_steps.index(
        upload_assets_downloads[0]
    ) < upload_assets_steps.index(gh_release_steps[0])


def test_pypi_workflow_checksums_sbom_and_attestations(tmp_path):
    """Verify pypi.yml generates LF pypi-SHA256SUMS.txt, CycloneDX SBOM, GitHub attestations, and release assets."""
    import hashlib
    import re
    import shutil
    import subprocess
    import sys

    workflow = _load_pypi_workflow()
    jobs = workflow.get("jobs") or {}
    build_steps = jobs["build-pypi"]["steps"]

    # 1. Checksum generation step in build-pypi
    checksum_steps = [s for s in build_steps if "checksum" in s.get("name", "").lower()]
    assert len(checksum_steps) == 1
    checksum_step = checksum_steps[0]
    assert "if" not in checksum_step
    assert checksum_step.get("shell") == "python"
    script = checksum_step.get("run", "")
    assert "hashlib.sha256" in script
    assert "${{" not in script

    smoke_idx = next(
        i
        for i, s in enumerate(build_steps)
        if "smoke" in s.get("name", "").lower() and "uv venv" in s.get("run", "")
    )
    checksum_idx = build_steps.index(checksum_step)

    # 2. Anchore Syft CycloneDX SBOM step in build-pypi
    syft_steps = _steps_using(
        build_steps,
        "anchore/sbom-action@dfcb83b97731532d72be422cbc51ee64adb6fd56",
    )
    assert len(syft_steps) == 1
    syft_step = syft_steps[0]
    assert "if" not in syft_step
    syft_with = syft_step.get("with") or {}
    assert syft_with.get("path") == "dist"
    assert "file" not in syft_with
    assert syft_with.get("format") == "cyclonedx-json"
    assert syft_with.get("output-file") == "pypi-supply-chain/pypi.sbom.cdx.json"
    assert syft_with.get("upload-artifact") is False
    assert syft_with.get("upload-release-assets") is False

    # 3. Supply-chain artifact upload in build-pypi
    supply_chain_upload = next(
        s
        for s in _steps_using(
            build_steps,
            "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
        )
        if (s.get("with") or {}).get("name") == "pypi-supply-chain"
    )
    supply_chain_with = supply_chain_upload.get("with") or {}
    assert str(supply_chain_with.get("path", "")).rstrip("/") == "pypi-supply-chain"
    assert supply_chain_with.get("if-no-files-found") == "error"
    assert supply_chain_with.get("retention-days") == 7

    syft_idx = build_steps.index(syft_step)
    supply_chain_upload_idx = build_steps.index(supply_chain_upload)
    assert smoke_idx < checksum_idx < syft_idx < supply_chain_upload_idx

    # 4. Execute the checksum script against fake wheel and sdist archives
    case_dir = tmp_path / "valid"
    dist_dir = case_dir / "dist"
    dist_dir.mkdir(parents=True)
    wheel_name = "smart_autosorter-0.1.0-py3-none-any.whl"
    sdist_name = "smart_autosorter-0.1.0.tar.gz"
    wheel_bytes = b"fake-wheel-archive-bytes"
    sdist_bytes = b"fake-sdist-archive-bytes"
    (dist_dir / wheel_name).write_bytes(wheel_bytes)
    (dist_dir / sdist_name).write_bytes(sdist_bytes)

    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=case_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout

    # dist/ must stay clean of checksum or SBOM files for gh-action-pypi-publish
    assert sorted(p.name for p in dist_dir.iterdir()) == sorted(
        [wheel_name, sdist_name]
    )

    checksums_file = case_dir / "pypi-supply-chain" / "pypi-SHA256SUMS.txt"
    assert checksums_file.is_file()
    raw_bytes = checksums_file.read_bytes()
    assert b"\r" not in raw_bytes
    decoded = raw_bytes.decode("utf-8")
    lines = decoded.splitlines(keepends=True)
    assert len(lines) == 2

    sha256_line_re = re.compile(r"^[0-9a-f]{64}  [^\r\n]+\n$")
    for line in lines:
        assert sha256_line_re.match(line), f"Unexpected checksum line: {line!r}"

    expected_lines = [
        f"{hashlib.sha256(payload).hexdigest().lower()}  {name}\n"
        for name, payload in sorted(
            [(wheel_name, wheel_bytes), (sdist_name, sdist_bytes)],
            key=lambda item: item[0],
        )
    ]
    assert lines == expected_lines

    sha256sum_bin = shutil.which("sha256sum")
    if sha256sum_bin:
        chk = subprocess.run(
            [sha256sum_bin, "-c", str(checksums_file)],
            cwd=dist_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk.returncode == 0, chk.stderr or chk.stdout

    # Missing sdist must fail closed
    incomplete_dir = tmp_path / "missing-sdist"
    (incomplete_dir / "dist").mkdir(parents=True)
    (incomplete_dir / "dist" / wheel_name).write_bytes(wheel_bytes)
    bad_res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=incomplete_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_res.returncode != 0

    # 5. attest-pypi job runs after publish-pypi under environment: pypi and mints provenance + SBOM attestations
    attest_job = jobs["attest-pypi"]
    assert attest_job.get("needs") == ["publish-pypi"]
    assert attest_job.get("if") == "success() && github.event_name == 'release'"
    assert attest_job.get("runs-on") == "ubuntu-latest"
    assert attest_job.get("timeout-minutes") == 15
    attest_env_cfg = attest_job.get("environment")
    if isinstance(attest_env_cfg, dict):
        assert attest_env_cfg.get("name") == "pypi"
    else:
        assert attest_env_cfg == "pypi"
    assert attest_job.get("permissions") == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }

    attest_steps = attest_job.get("steps") or []
    download_steps = _steps_using(
        attest_steps,
        "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
    )
    assert len(download_steps) == 2
    downloads_by_name = {
        (s.get("with") or {}).get("name"): str(
            (s.get("with") or {}).get("path", "")
        ).rstrip("/")
        for s in download_steps
    }
    assert downloads_by_name == {
        "pypi-dist": "dist",
        "pypi-supply-chain": "pypi-supply-chain",
    }

    prov_steps = _steps_using(
        attest_steps,
        "actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8",
    )
    assert len(prov_steps) == 1
    prov_subjects = {
        line.strip()
        for line in str(
            (prov_steps[0].get("with") or {}).get("subject-path", "")
        ).splitlines()
        if line.strip()
    }
    assert prov_subjects == {"dist/*.whl", "dist/*.tar.gz"}

    sbom_attest_steps = _steps_using(
        attest_steps,
        "actions/attest-sbom@c604332985a26aa8cf1bdc465b92731239ec6b9e",
    )
    assert len(sbom_attest_steps) == 1
    sbom_attest_with = sbom_attest_steps[0].get("with") or {}
    sbom_subjects = {
        line.strip()
        for line in str(sbom_attest_with.get("subject-path", "")).splitlines()
        if line.strip()
    }
    assert sbom_subjects == {"dist/*.whl", "dist/*.tar.gz"}
    assert sbom_attest_with.get("sbom-path") == "pypi-supply-chain/pypi.sbom.cdx.json"

    last_download_idx = max(attest_steps.index(s) for s in download_steps)
    assert last_download_idx < attest_steps.index(prov_steps[0])
    assert last_download_idx < attest_steps.index(sbom_attest_steps[0])

    # 6. upload-pypi-release-assets job attaches pypi-SHA256SUMS.txt and pypi.sbom.cdx.json to GitHub Release
    upload_assets_job = jobs["upload-pypi-release-assets"]
    assert upload_assets_job.get("needs") == ["attest-pypi"]
    assert upload_assets_job.get("if") == "success() && github.event_name == 'release'"
    assert upload_assets_job.get("runs-on") == "ubuntu-latest"
    assert upload_assets_job.get("timeout-minutes") == 15
    assert upload_assets_job.get("permissions") == {"contents": "write"}

    upload_assets_steps = upload_assets_job.get("steps") or []
    supply_chain_downloads = _steps_using(
        upload_assets_steps,
        "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
    )
    assert len(supply_chain_downloads) == 1
    assert (supply_chain_downloads[0].get("with") or {}).get(
        "name"
    ) == "pypi-supply-chain"
    assert (
        str((supply_chain_downloads[0].get("with") or {}).get("path", "")).rstrip("/")
        == "pypi-supply-chain"
    )

    gh_release_steps = _steps_using(
        upload_assets_steps,
        "softprops/action-gh-release@76df9a0d4636bcedaa4271df5a97749b18adabf5",
    )
    assert len(gh_release_steps) == 1
    gh_release_with = gh_release_steps[0].get("with") or {}
    assert gh_release_with.get("tag_name") == "${{ github.event.release.tag_name }}"
    release_files = {
        line.strip()
        for line in str(gh_release_with.get("files", "")).splitlines()
        if line.strip()
    }
    assert release_files == {
        "pypi-supply-chain/pypi-SHA256SUMS.txt",
        "pypi-supply-chain/pypi.sbom.cdx.json",
    }
    assert upload_assets_steps.index(
        supply_chain_downloads[0]
    ) < upload_assets_steps.index(gh_release_steps[0])


def test_pypi_workflow_tag_version_validation_script(tmp_path):
    """Verify the release tag validation step accepts matching tags and rejects mismatches."""
    import subprocess
    import sys

    workflow = _load_pypi_workflow()
    build_steps = workflow["jobs"]["build-pypi"]["steps"]
    tag_step = next(
        s
        for s in build_steps
        if "tag" in s.get("name", "").lower() and "pyproject.toml" in s.get("run", "")
    )
    script = tag_step["run"]

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "smart-autosorter"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    for valid_tag in ("v0.1.0", "0.1.0"):
        env = os.environ.copy()
        env["RELEASE_TAG"] = valid_tag
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout

    for invalid_tag in ("", "v0.1.1", "v0.2.0", "vv0.1.0", "release-0.1.0"):
        env = os.environ.copy()
        env["RELEASE_TAG"] = invalid_tag
        res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"Expected failure for invalid tag {invalid_tag!r}"


def _write_fake_dist_artifacts(
    dist_dir,
    *,
    wheel_description: str,
    sdist_description: str,
) -> None:
    import io
    import tarfile
    import zipfile

    dist_dir.mkdir(parents=True, exist_ok=True)
    header = (
        "Metadata-Version: 2.4\n"
        "Name: smart-autosorter\n"
        "Version: 0.1.0\n"
        "Description-Content-Type: text/markdown\n\n"
    )
    wheel_path = dist_dir / "smart_autosorter-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(
            "smart_autosorter-0.1.0.dist-info/METADATA",
            header + wheel_description,
        )

    sdist_path = dist_dir / "smart_autosorter-0.1.0.tar.gz"
    pkg_info_bytes = (header + sdist_description).encode("utf-8")
    with tarfile.open(sdist_path, "w:gz") as tf:
        info = tarfile.TarInfo("smart_autosorter-0.1.0/PKG-INFO")
        info.size = len(pkg_info_bytes)
        tf.addfile(info, io.BytesIO(pkg_info_bytes))


def test_pypi_workflow_metadata_readme_validation_script(tmp_path):
    """Verify pypi.yml metadata validation accepts absolute PyPI READMEs and rejects relative links/images."""
    import subprocess
    import sys

    workflow = _load_pypi_workflow()
    build_steps = workflow["jobs"]["build-pypi"]["steps"]
    validate_step = next(
        s
        for s in build_steps
        if "METADATA" in s.get("run", "") and "PKG-INFO" in s.get("run", "")
    )
    script = validate_step["run"]

    valid_description = (
        "<picture>\n"
        '  <source srcset="https://raw.githubusercontent.com/fderuiter/sortify/main/docs/assets/hero-banner.svg" />\n'
        '  <img src="https://raw.githubusercontent.com/fderuiter/sortify/main/docs/assets/hero-banner.svg" />\n'
        "</picture>\n"
        '<a href="#features">Features</a>\n'
        '<a href="mailto:security@example.com">Email</a>\n'
        '<a href="https://github.com/fderuiter/sortify/blob/main/LICENSE">License</a>\n'
        "[Docs](https://github.com/fderuiter/sortify/blob/main/docs/user_guide.md)\n"
        "> **Tip:**\n"
        "> Safe callout.\n"
        "```html\n"
        '<img src="docs/assets/ignored.svg" />\n'
        "> [!TIP]\n"
        "```\n"
    )

    good_dir = tmp_path / "good"
    _write_fake_dist_artifacts(
        good_dir / "dist",
        wheel_description=valid_description,
        sdist_description=valid_description,
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=good_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout

    invalid_cases = {
        "relative_src": valid_description + '\n<img src="docs/assets/a.svg" />\n',
        "relative_srcset": valid_description
        + '\n<source srcset="docs/assets/a.svg 1x" />\n',
        "relative_href": valid_description + '\n<a href="PRIVACY.md">Privacy</a>\n',
        "relative_markdown_link": valid_description
        + "\nSee [Guide](docs/user_guide.md).\n",
        "raw_github_alert": valid_description + "\n> [!NOTE]\n> Unrewritten.\n",
        "missing_absolute_svg": (
            '<a href="https://github.com/fderuiter/sortify/blob/main/LICENSE">License</a>\n'
        ),
    }

    for case_name, bad_desc in invalid_cases.items():
        case_dir = tmp_path / case_name
        _write_fake_dist_artifacts(
            case_dir / "dist",
            wheel_description=bad_desc,
            sdist_description=valid_description,
        )
        bad_res = subprocess.run(
            [sys.executable, "-c", script],
            cwd=case_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_res.returncode != 0, f"Expected failure for wheel case {case_name}"

    sdist_bad_dir = tmp_path / "sdist_bad"
    _write_fake_dist_artifacts(
        sdist_bad_dir / "dist",
        wheel_description=valid_description,
        sdist_description=valid_description + "\n[Broken](LICENSE)\n",
    )
    sdist_res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=sdist_bad_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sdist_res.returncode != 0, (
        "Expected failure when sdist PKG-INFO has relative link"
    )


def test_hatch_build_resolve_readme_ref():
    """Verify hatch_build.resolve_readme_ref handles explicit overrides, tag builds, and default main."""
    import hatch_build

    assert hatch_build.resolve_readme_ref("0.1.0", {}) == "main"
    assert (
        hatch_build.resolve_readme_ref("0.1.0", {"GITHUB_REF_TYPE": "branch"}) == "main"
    )
    assert (
        hatch_build.resolve_readme_ref("0.1.0", {"GITHUB_REF_TYPE": "tag"}) == "v0.1.0"
    )
    assert (
        hatch_build.resolve_readme_ref("v0.2.0", {"GITHUB_REF_TYPE": "tag"}) == "v0.2.0"
    )
    assert hatch_build.resolve_readme_ref("", {"GITHUB_REF_TYPE": "tag"}) == "main"
    assert (
        hatch_build.resolve_readme_ref(
            "0.1.0",
            {
                "GITHUB_REF_TYPE": "tag",
                "SORTIFY_PYPI_README_REF": "release-custom",
            },
        )
        == "release-custom"
    )


def test_hatch_build_rewrite_readme_edge_cases():
    """Verify hatch_build.rewrite_readme_for_pypi rewrites relative assets/links and preserves anchors, mailto, and code fences."""
    import hatch_build

    sample = (
        "<picture>\n"
        '  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/tui-plan-dark.svg 1x, ./docs/assets/tui-plan-light.svg 2x" />\n'
        '  <img alt="Banner" src="docs/assets/hero-banner.svg" width="960" />\n'
        "</picture>\n"
        '<a href="LICENSE">License</a>\n'
        '<a href="CONTRIBUTING.md#5-minute-quickstart">Quickstart</a>\n'
        '<a href="#features">Features</a>\n'
        '<a href="mailto:test@example.com">Mail</a>\n'
        '<a href="https://pypi.org/project/smart-autosorter/">PyPI</a>\n'
        'See [Starter](examples/rules/downloads_starter.json "Starter Pack") and ![Hero](docs/assets/hero-banner.svg).\n'
        "Linked badge: [![Badge](docs/assets/hero-banner.svg)](PRIVACY.md).\n"
        'Inline code stays intact: `[Stay](LICENSE)` and `src="docs/assets/hero-banner.svg"`.\n'
        "> [!TIP]\n"
        "> Use `--dry-run` first.\n"
        "> [!NOTE]\n"
        "> Offline by default.\n"
        "```markdown\n"
        "![Keep](docs/assets/hero-banner.svg)\n"
        '<a href="LICENSE">Keep</a>\n'
        "> [!TIP]\n"
        "```\n"
        "~~~\n"
        "[KeepTilde](PRIVACY.md)\n"
        "~~~\n"
    )

    rewritten = hatch_build.rewrite_readme_for_pypi(sample, ref="v0.1.0")

    assert (
        'srcset="https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/tui-plan-dark.svg 1x, '
        'https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/tui-plan-light.svg 2x"'
        in rewritten
    )
    assert (
        'src="https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/hero-banner.svg"'
        in rewritten
    )
    assert (
        'href="https://github.com/fderuiter/sortify/blob/v0.1.0/LICENSE"' in rewritten
    )
    assert (
        'href="https://github.com/fderuiter/sortify/blob/v0.1.0/CONTRIBUTING.md#5-minute-quickstart"'
        in rewritten
    )
    assert 'href="#features"' in rewritten
    assert 'href="mailto:test@example.com"' in rewritten
    assert 'href="https://pypi.org/project/smart-autosorter/"' in rewritten
    assert (
        '[Starter](https://github.com/fderuiter/sortify/blob/v0.1.0/examples/rules/downloads_starter.json "Starter Pack")'
        in rewritten
    )
    assert (
        "![Hero](https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/hero-banner.svg)"
        in rewritten
    )
    assert (
        "[![Badge](https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/hero-banner.svg)]"
        "(https://github.com/fderuiter/sortify/blob/v0.1.0/PRIVACY.md)" in rewritten
    )
    assert "`[Stay](LICENSE)`" in rewritten
    assert '`src="docs/assets/hero-banner.svg"`' in rewritten
    assert "> **Tip:**\n> Use `--dry-run` first." in rewritten
    assert "> **Note:**\n> Offline by default." in rewritten
    assert (
        '```markdown\n![Keep](docs/assets/hero-banner.svg)\n<a href="LICENSE">Keep</a>\n> [!TIP]\n```'
        in rewritten
    )
    assert "~~~\n[KeepTilde](PRIVACY.md)\n~~~" in rewritten


def test_hatch_build_metadata_hook_rewrites_repo_readme(monkeypatch):
    """Verify CustomMetadataHook.update rewrites the real README.md cleanly for PyPI."""
    from html.parser import HTMLParser
    from pathlib import Path

    import hatch_build

    monkeypatch.delenv("SORTIFY_PYPI_README_REF", raising=False)
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")

    hook = hatch_build.CustomMetadataHook(root=str(Path.cwd()), config={})
    metadata: dict[str, object] = {"version": "0.1.0"}
    hook.update(metadata)

    readme_meta = metadata["readme"]
    assert isinstance(readme_meta, dict)
    assert readme_meta["content-type"] == "text/markdown"
    text = str(readme_meta["text"])

    class _PictureImgParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._in_picture = False
            self.picture_img_srcs: list[str] = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            if tag == "picture":
                self._in_picture = True
            elif tag == "img" and self._in_picture:
                src = dict(attrs).get("src") or ""
                self.picture_img_srcs.append(src)

        def handle_endtag(self, tag: str) -> None:
            if tag == "picture":
                self._in_picture = False

    parser = _PictureImgParser()
    parser.feed(text)
    assert len(parser.picture_img_srcs) >= 7
    for img_src in parser.picture_img_srcs:
        assert img_src.startswith(
            "https://raw.githubusercontent.com/fderuiter/sortify/v0.1.0/docs/assets/"
        )

    assert 'href="https://pypi.org/project/smart-autosorter/"' in text
    assert 'href="https://github.com/fderuiter/sortify/releases"' in text
    assert 'href="#features"' in text
    assert "> **Tip:**" in text
    assert "> **Note:**" in text
    assert "> [!TIP]" not in text
    assert "> [!NOTE]" not in text


def _load_sync_release_notes_workflow():
    workflow_path = os.path.join(".github", "workflows", "sync-release-notes.yml")
    assert os.path.exists(workflow_path), f"Workflow file missing: {workflow_path}"
    with open(workflow_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_sync_release_notes_workflow_triggers_permissions_pinning_and_skip_behavior():
    """Verify sync-release-notes.yml uses least-privilege jobs, SHA pins, and skips unreleased push tags."""
    import re

    full_sha_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
    workflow = _load_sync_release_notes_workflow()

    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict)
    assert triggers.get("release") == {"types": ["published"]}

    push_trigger = triggers.get("push") or {}
    assert push_trigger.get("branches") == ["main"]
    assert "docs/releases/*.md" in (push_trigger.get("paths") or [])

    dispatch_inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
    tag_input = dispatch_inputs.get("tag") or {}
    assert tag_input.get("type") == "string"
    assert tag_input.get("required") is True

    assert workflow.get("permissions") == {}
    concurrency = workflow.get("concurrency") or {}
    assert concurrency.get("cancel-in-progress") is False

    jobs = workflow.get("jobs") or {}
    assert set(jobs) == {"validate", "sync"}

    validate_job = jobs["validate"]
    assert validate_job.get("runs-on") == "ubuntu-latest"
    assert validate_job.get("timeout-minutes") == 10
    assert validate_job.get("permissions") == {"contents": "read"}
    validate_steps = validate_job.get("steps") or []
    for step in validate_steps:
        if "uses" in step:
            assert full_sha_re.match(step["uses"]), (
                f"Action must be pinned to 40-char SHA, got {step['uses']!r}"
            )
    validate_checkouts = _steps_using(validate_steps, "actions/checkout@")
    assert len(validate_checkouts) == 1
    assert (validate_checkouts[0].get("with") or {}).get("persist-credentials") is False

    resolve_step = next(
        (
            s
            for s in validate_steps
            if "scripts/validate_release_notes.py" in s.get("run", "")
        ),
        None,
    )
    assert resolve_step is not None
    assert resolve_step.get("shell") == "python"
    assert "${{" not in resolve_step.get("run", "")

    sync_job = jobs["sync"]
    assert sync_job.get("runs-on") == "ubuntu-latest"
    assert sync_job.get("timeout-minutes") == 10
    assert sync_job.get("needs") == ["validate"]
    assert sync_job.get("permissions") == {"contents": "write"}
    sync_steps = sync_job.get("steps") or []
    for step in sync_steps:
        if "uses" in step:
            assert full_sha_re.match(step["uses"]), (
                f"Action must be pinned to 40-char SHA, got {step['uses']!r}"
            )
    sync_checkouts = _steps_using(sync_steps, "actions/checkout@")
    assert len(sync_checkouts) == 1
    assert (sync_checkouts[0].get("with") or {}).get("persist-credentials") is False

    edit_step = next(
        (s for s in sync_steps if "gh release edit" in s.get("run", "")),
        None,
    )
    assert edit_step is not None
    edit_run = edit_step.get("run", "")
    assert "--notes-file" in edit_run
    assert "gh release view" in edit_run
    assert 'EVENT_NAME" = "push"' in edit_run
    assert "${{" not in edit_run
    assert (edit_step.get("env") or {}).get("GH_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"


def test_mkdocs_nav_includes_v0_1_0_release_notes():
    """Verify mkdocs.yml exposes docs/releases/v0.1.0.md in the Releases navigation section."""
    from pathlib import Path

    mkdocs_text = Path("mkdocs.yml").read_text(encoding="utf-8")
    assert "- Releases:" in mkdocs_text
    assert "releases/v0.1.0.md" in mkdocs_text
    assert Path("docs/releases/v0.1.0.md").is_file()


def test_validate_changelog_repo_passes(capsys):
    """Verify repository CHANGELOG.md passes validation for the current pyproject.toml version."""
    from pathlib import Path

    from scripts.validate_changelog import main, validate_changelog

    errors = validate_changelog(Path.cwd())
    assert errors == []

    rc = main(["--repo-root", str(Path.cwd())])
    assert rc == 0
    captured = capsys.readouterr()
    assert "Changelog validation passed" in captured.out


def test_validate_changelog_valid_versions(tmp_path):
    """Verify validate_changelog accepts valid X.Y.0, patch X.Y.Z (Z > 0), and pre-release entries."""
    from scripts.validate_changelog import (
        main,
        requires_added_section,
        validate_changelog_text,
    )

    assert requires_added_section("0.1.0") is True
    assert requires_added_section("1.0.0") is True
    assert requires_added_section("0.1.1") is False
    assert requires_added_section("0.2.0a1") is False

    changelog = tmp_path / "CHANGELOG.md"
    pyproject = tmp_path / "pyproject.toml"

    # 1. Valid 0.1.0 entry with ### Added and ### Changed
    valid_010 = (
        "# Changelog\n\n"
        "## [Unreleased]\n\n"
        "## [0.1.0] - 2026-12-15\n\n"
        "### Added\n\n"
        "- Safety-first moves and interactive Textual TUI.\n\n"
        "### Changed\n\n"
        "- **Breaking:** Scoped SORTIFY_ env vars.\n"
    )
    assert validate_changelog_text(valid_010, "0.1.0", changelog) == []

    # 2. Valid patch release 0.1.1 without ### Added
    valid_patch = (
        "# Changelog\n\n"
        "## [0.1.1] - 2026-12-20\n\n"
        "### Fixed\n\n"
        "- Fix symlink traversal on Windows.\n\n"
        "## [0.1.0] - 2026-12-15\n\n"
        "### Added\n\n"
        "- Initial release.\n"
    )
    assert validate_changelog_text(valid_patch, "0.1.1", changelog) == []

    # 3. Valid pre-release 0.2.0a1 matching exact heading without ### Added
    valid_prerelease = (
        "# Changelog\n\n"
        "## [0.2.0a1] - 2026-12-22\n\n"
        "### Changed\n\n"
        "- Preview CLI output adjustments.\n"
    )
    assert validate_changelog_text(valid_prerelease, "0.2.0a1", changelog) == []

    # Verify CLI end-to-end with pyproject.toml for patch release
    pyproject.write_text(
        '[project]\nname = "smart-autosorter"\nversion = "0.1.1"\n',
        encoding="utf-8",
    )
    changelog.write_text(valid_patch, encoding="utf-8")
    assert main(["--repo-root", str(tmp_path)]) == 0


def test_validate_changelog_rejects_missing_empty_and_incomplete_entries(
    tmp_path, capsys
):
    """Verify validate_changelog rejects missing headings, empty sections, and X.Y.0 entries lacking ### Added."""
    from scripts.validate_changelog import main, validate_changelog_text

    changelog = tmp_path / "CHANGELOG.md"
    pyproject = tmp_path / "pyproject.toml"

    # 1. Missing version heading
    missing_heading = (
        "# Changelog\n\n## [0.1.0] - 2026-12-15\n\n### Added\n\n- Initial release.\n"
    )
    errs = validate_changelog_text(missing_heading, "0.2.0", changelog)
    assert len(errs) == 1
    assert "Missing changelog heading '## [0.2.0] - YYYY-MM-DD'" in errs[0].message

    # 2. Heading without YYYY-MM-DD date does not match
    no_date = "# Changelog\n\n## [0.1.0]\n\n### Added\n\n- Initial release.\n"
    errs = validate_changelog_text(no_date, "0.1.0", changelog)
    assert len(errs) == 1
    assert "Missing changelog heading" in errs[0].message

    # 3. Invalid calendar date
    bad_date = (
        "# Changelog\n\n## [0.1.0] - 2026-02-30\n\n### Added\n\n- Initial release.\n"
    )
    errs = validate_changelog_text(bad_date, "0.1.0", changelog)
    assert any("invalid ISO date" in e.message for e in errs)

    # 4. Empty release section (no Keep a Changelog subsections)
    empty_release = "# Changelog\n\n## [0.1.1] - 2026-12-20\n\nNothing yet.\n"
    errs = validate_changelog_text(empty_release, "0.1.1", changelog)
    assert any("at least one Keep a Changelog subsection" in e.message for e in errs)

    # 5. Empty subsection (heading present, no bullet entries)
    empty_subsection = (
        "# Changelog\n\n## [0.1.1] - 2026-12-20\n\n### Fixed\n\nNo bullets here.\n"
    )
    errs = validate_changelog_text(empty_subsection, "0.1.1", changelog)
    assert any("must contain at least one bullet entry" in e.message for e in errs)
    assert any("at least one Keep a Changelog subsection" in e.message for e in errs)

    # 6. X.Y.0 release missing ### Added (only ### Changed)
    missing_added = (
        "# Changelog\n\n"
        "## [0.1.0] - 2026-12-15\n\n"
        "### Changed\n\n"
        "- Breaking change only.\n"
    )
    errs = validate_changelog_text(missing_added, "0.1.0", changelog)
    assert any("requires a non-empty '### Added' subsection" in e.message for e in errs)

    # 7. X.Y.0 release with empty ### Added and populated ### Changed
    empty_added = (
        "# Changelog\n\n"
        "## [0.2.0] - 2026-12-25\n\n"
        "### Added\n\n"
        "### Changed\n\n"
        "- Updated behavior.\n"
    )
    errs = validate_changelog_text(empty_added, "0.2.0", changelog)
    assert any("must contain at least one bullet entry" in e.message for e in errs)
    assert any("requires a non-empty '### Added' subsection" in e.message for e in errs)

    # 8. Duplicate matching version heading
    duplicate_heading = (
        "# Changelog\n\n"
        "## [0.1.1] - 2026-12-20\n\n"
        "### Fixed\n\n"
        "- First fix.\n\n"
        "## [0.1.1] - 2026-12-21\n\n"
        "### Fixed\n\n"
        "- Second fix.\n"
    )
    errs = validate_changelog_text(duplicate_heading, "0.1.1", changelog)
    assert any("Duplicate changelog heading" in e.message for e in errs)

    # 9. CLI error paths: missing CHANGELOG.md and missing [project].version
    pyproject.write_text(
        '[project]\nname = "smart-autosorter"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    assert main(["--repo-root", str(tmp_path)]) == 1
    assert "Changelog file not found" in capsys.readouterr().err

    pyproject.write_text('[project]\nname = "smart-autosorter"\n', encoding="utf-8")
    changelog.write_text(missing_heading, encoding="utf-8")
    assert main(["--repo-root", str(tmp_path)]) == 1
    assert "Missing [project].version" in capsys.readouterr().err
