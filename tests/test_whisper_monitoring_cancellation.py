import sys
import time
from unittest.mock import MagicMock

from app.core.extractor_strategies import AudioExtractor, get_audio_duration


def test_get_audio_duration_fallbacks(tmp_path):
    # Test WAV duration
    wav_file = tmp_path / "test.wav"
    wav_file.touch()  # Empty WAV
    assert get_audio_duration(str(wav_file)) == 0.0

    mp3_file = tmp_path / "test.mp3"
    # Create 16000 bytes MP3 file -> should be 1.0 second duration estimate
    with open(mp3_file, "wb") as f:
        f.write(b"\x00" * 16000)
    assert get_audio_duration(str(mp3_file)) == 1.0

    m4a_file = tmp_path / "test.m4a"
    # Create 24000 bytes M4A file -> should be 2.0 second duration estimate
    with open(m4a_file, "wb") as f:
        f.write(b"\x00" * 24000)
    assert get_audio_duration(str(m4a_file)) == 2.0


def test_audio_extractor_real_time_progress_and_cancellation(tmp_path, monkeypatch):
    # Create a dummy audio file
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()

    # Create a mock Whisper python script that simulates Whisper outputting progress
    mock_script = tmp_path / "mock_whisper.py"
    with open(mock_script, "w") as f:
        f.write("""import sys
import time

# Output a standard Whisper segment timestamp
print("[00:00.000 --> 00:05.000] Hello segment 1", flush=True)
time.sleep(0.01)
print("[00:05.000 --> 00:10.000] Hello segment 2", flush=True)
time.sleep(0.01)
print("[00:10.000 --> 00:15.000] Hello segment 3", flush=True)
time.sleep(0.01)
print("[00:15.000 --> 00:20.000] Hello segment 4", flush=True)
""")

    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir()
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    extractor = AudioExtractor()
    settings = MagicMock()
    settings.AI_CONSENT_GRANTED = True
    # Configure the extractor to use our mock script with unbuffered output (-u)
    settings.WHISPER_CMD = [sys.executable, "-u", str(mock_script)]

    progress_vals = []

    def progress_cb(pct):
        progress_vals.append(pct)

    from unittest.mock import patch

    from app.core.env_helper import run_background_process as real_run
    from app.core.env_helper import spawn_background_process as real_spawn

    def mock_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        return real_spawn(cmd, *args, **kwargs)

    def mock_run(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        return real_run(cmd, *args, **kwargs)

    # Let's run transcription and verify we get real-time progress updates!
    with (
        patch("app.core.env_helper.spawn_background_process", side_effect=mock_spawn),
        patch("app.core.env_helper.run_background_process", side_effect=mock_run),
    ):
        text = extractor.extract(
            str(dummy_wav),
            settings=settings,
            progress_callback=progress_cb,
        )

    # Since the script runs to completion (unless cancelled), it should output transcription
    assert "Hello segment 1" in text
    assert "Hello segment 2" in text
    assert "Hello segment 3" in text
    assert "Hello segment 4" in text

    # Since we got timestamps up to 20 seconds, and total duration was 100.0 (fallback),
    # the progressive percentages should match the timestamps parsed:
    # 5.0 / 100 = 0.05
    # 10.0 / 100 = 0.10
    # 15.0 / 100 = 0.15
    # 20.0 / 100 = 0.20
    # We use approximate matching to prevent architectural float inequality issues
    assert any(abs(p - 0.05) < 1e-4 for p in progress_vals)
    assert any(abs(p - 0.10) < 1e-4 for p in progress_vals)
    assert any(abs(p - 0.15) < 1e-4 for p in progress_vals)
    assert any(abs(p - 0.20) < 1e-4 for p in progress_vals)


def test_audio_extractor_active_cancellation(tmp_path, monkeypatch):
    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()

    mock_script = tmp_path / "mock_whisper_cancel.py"
    with open(mock_script, "w") as f:
        f.write("""import sys
import time

print("[00:00.000 --> 00:05.000] Hello segment 1", flush=True)
time.sleep(10.0) # Long sleep that we will cancel during
print("[00:05.000 --> 00:10.000] Hello segment 2", flush=True)
""")

    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir()
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    extractor = AudioExtractor()
    settings = MagicMock()
    settings.AI_CONSENT_GRANTED = True
    # Configure the extractor to use our mock script with unbuffered output (-u)
    settings.WHISPER_CMD = [sys.executable, "-u", str(mock_script)]

    # We will trigger cancellation via cancel_check after we see the first progress update
    cancel_requested = False
    cancel_time = None

    def cancel_check():
        return cancel_requested

    progress_vals = []

    def progress_cb(pct):
        nonlocal cancel_requested, cancel_time
        progress_vals.append(pct)
        # Cancel on the first progress update
        cancel_requested = True
        if cancel_time is None:
            cancel_time = time.time()

    from unittest.mock import patch

    from app.core.env_helper import run_background_process as real_run
    from app.core.env_helper import spawn_background_process as real_spawn

    def mock_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        return real_spawn(cmd, *args, **kwargs)

    def mock_run(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        return real_run(cmd, *args, **kwargs)

    start_time = time.time()
    with (
        patch("app.core.env_helper.spawn_background_process", side_effect=mock_spawn),
        patch("app.core.env_helper.run_background_process", side_effect=mock_run),
    ):
        text = extractor.extract(
            str(dummy_wav),
            settings=settings,
            progress_callback=progress_cb,
            cancel_check=cancel_check,
        )
    elapsed = time.time() - start_time

    # Verification:
    # 1. The status must indicate cancellation
    assert text == "[STATUS:CANCELLED]"
    # 2. The cancellation must terminate the active process immediately (within 8 seconds to be safe on slow VM runners)
    if cancel_time is not None:
        elapsed_after_cancel = time.time() - cancel_time
        assert elapsed_after_cancel < 8.0
    else:
        assert elapsed < 8.0
    # 3. Only the first progress was registered
    assert any(abs(p - 0.05) < 1e-4 for p in progress_vals)
    assert all(p < 0.08 for p in progress_vals)


def test_audio_extractor_gpu_device_and_fallback(tmp_path, monkeypatch):
    """Test that the AudioExtractor targets cuda device when GPU is enabled, and falls back to CPU if spawning fails."""
    from unittest.mock import patch

    dummy_wav = tmp_path / "test.wav"
    dummy_wav.touch()

    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir()
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    extractor = AudioExtractor()
    settings = MagicMock()
    settings.AI_CONSENT_GRANTED = True
    settings.AUDIO_GPU_ENABLED = True
    settings.WHISPER_CMD = "whisper"

    # We will mock spawn_background_process to inspect the command passed
    mock_spawn = MagicMock()
    # Let the first spawn fail with an exception to simulate a GPU spawn error,
    # and the second spawn succeed with a mock process
    mock_process = MagicMock()
    mock_process.stdout.readline.return_value = ""
    mock_process.returncode = 0

    mock_spawn.side_effect = [Exception("GPU Spawn Fail"), mock_process]

    with (
        patch("app.core.env_helper.is_cuda_available", return_value=True),
        patch("app.core.env_helper.is_mps_available", return_value=False),
        patch("app.core.env_helper.spawn_background_process", mock_spawn),
    ):
        text = extractor.extract(str(dummy_wav), settings=settings)

        # It should try once with GPU (cuda), fail, then retry with CPU
        assert mock_spawn.call_count == 2

        # Verify first call had --device cuda
        first_call_cmd = mock_spawn.call_args_list[0][0][0]
        assert "--device" in first_call_cmd
        assert "cuda" in first_call_cmd

        # Verify second call had --device cpu
        second_call_cmd = mock_spawn.call_args_list[1][0][0]
        assert "--device" in second_call_cmd
        assert "cpu" in second_call_cmd


def _write_file_writing_whisper_stub(
    script_path,
    *,
    sleep_seconds: float = 0.0,
    transcript_line: str = "Confidential patient transcript",
) -> None:
    script_path.write_text(
        f"""import pathlib
import sys
import time

args = sys.argv[1:]
output_dir = "."
audio_path = None
value_flags = {{"--output_format", "--device", "--model_dir", "--output_dir", "-o"}}

i = 0
while i < len(args):
    arg = args[i]
    if arg in ("--output_dir", "-o") and i + 1 < len(args):
        output_dir = args[i + 1]
        i += 2
        continue
    if arg.startswith("--output_dir="):
        output_dir = arg.split("=", 1)[1]
        i += 1
        continue
    if arg.startswith("-o="):
        output_dir = arg.split("=", 1)[1]
        i += 1
        continue
    if arg in value_flags and i + 1 < len(args):
        i += 2
        continue
    if not arg.startswith("-") and audio_path is None:
        audio_path = arg
    i += 1

if audio_path is None:
    print("missing audio path", file=sys.stderr)
    sys.exit(2)

audio_file = pathlib.Path(audio_path)
if not audio_file.is_file():
    print(f"audio file not found: {{audio_path}}", file=sys.stderr)
    sys.exit(2)
_ = audio_file.read_bytes()

out_file = pathlib.Path(output_dir) / f"{{audio_file.stem}}.txt"
out_file.write_text({transcript_line!r} + "\\n", encoding="utf-8")

print("[00:00.000 --> 00:05.000] " + {transcript_line!r}, flush=True)
if {sleep_seconds!r} > 0:
    time.sleep({sleep_seconds!r})
    print("[00:05.000 --> 00:10.000] Second segment", flush=True)
""",
        encoding="utf-8",
    )


def _setup_stub_settings(tmp_path, monkeypatch, mock_script, **extra):
    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir(exist_ok=True)
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    settings = MagicMock()
    settings.AI_CONSENT_GRANTED = True
    settings.AUDIO_GPU_ENABLED = False
    settings.WHISPER_CMD = [sys.executable, "-u", str(mock_script)]
    for key, val in extra.items():
        setattr(settings, key, val)
    return settings


def test_whisper_compliant_wav_isolates_output_and_cleans_temp_dir(
    tmp_path, monkeypatch
):
    import os
    import stat
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    caller_cwd = tmp_path / "caller_cwd"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)

    wav_file = tmp_path / "patient_session_01.wav"
    wav_file.touch()

    mock_script = tmp_path / "whisper_stub.py"
    _write_file_writing_whisper_stub(mock_script)
    settings = _setup_stub_settings(tmp_path, monkeypatch, mock_script)

    captured_calls: list[tuple[list[str], str | None, int | None]] = []

    def spy_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        cwd = kwargs.get("cwd")
        mode = stat.S_IMODE(os.stat(cwd).st_mode) if cwd and os.name != "nt" else None
        captured_calls.append((list(cmd), cwd, mode))
        return real_spawn(cmd, *args, **kwargs)

    with patch("app.core.env_helper.spawn_background_process", side_effect=spy_spawn):
        text = AudioExtractor().extract(str(wav_file), settings=settings)

    assert "Confidential patient transcript" in text
    assert len(captured_calls) == 1
    cmd, cwd, mode = captured_calls[0]
    assert cwd is not None
    assert os.path.basename(cwd).startswith("sortify_audio_")
    assert "--output_dir" in cmd
    assert cmd[cmd.index("--output_dir") + 1] == cwd
    if os.name != "nt":
        assert mode == 0o700
    assert list(caller_cwd.iterdir()) == []
    assert not os.path.exists(cwd)


def test_whisper_succeeds_from_readonly_cwd(tmp_path, monkeypatch):
    import os
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    ro_cwd = tmp_path / "readonly_cwd"
    ro_cwd.mkdir()

    wav_file = tmp_path / "readonly_case.wav"
    wav_file.touch()

    mock_script = tmp_path / "whisper_stub_ro.py"
    _write_file_writing_whisper_stub(mock_script)
    settings = _setup_stub_settings(tmp_path, monkeypatch, mock_script)

    captured_cwds: list[str] = []

    def spy_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        if kwargs.get("cwd"):
            captured_cwds.append(kwargs["cwd"])
        return real_spawn(cmd, *args, **kwargs)

    os.chmod(ro_cwd, 0o555)
    try:
        monkeypatch.chdir(ro_cwd)
        with patch(
            "app.core.env_helper.spawn_background_process", side_effect=spy_spawn
        ):
            text = AudioExtractor().extract(str(wav_file), settings=settings)
    finally:
        os.chmod(ro_cwd, 0o755)

    assert "Confidential patient transcript" in text
    assert not text.startswith("[STATUS:ERROR:")
    assert list(ro_cwd.iterdir()) == []
    assert len(captured_cwds) == 1
    assert not os.path.exists(captured_cwds[0])


def test_whisper_relative_input_path_succeeds_with_isolated_cwd(tmp_path, monkeypatch):
    import os
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    caller_cwd = tmp_path / "caller_cwd"
    recordings = caller_cwd / "recordings"
    recordings.mkdir(parents=True)
    wav_file = recordings / "relative_note.wav"
    wav_file.touch()
    monkeypatch.chdir(caller_cwd)

    mock_script = tmp_path / "whisper_stub_rel.py"
    _write_file_writing_whisper_stub(mock_script)
    settings = _setup_stub_settings(tmp_path, monkeypatch, mock_script)

    captured_cwds: list[str] = []

    def spy_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        if kwargs.get("cwd"):
            captured_cwds.append(kwargs["cwd"])
        return real_spawn(cmd, *args, **kwargs)

    rel_path = os.path.join("recordings", "relative_note.wav")
    with patch("app.core.env_helper.spawn_background_process", side_effect=spy_spawn):
        text = AudioExtractor().extract(rel_path, settings=settings)

    assert "Confidential patient transcript" in text
    assert list(caller_cwd.glob("*.txt")) == []
    assert list(recordings.glob("*.txt")) == []
    assert len(captured_cwds) == 1
    assert not os.path.exists(captured_cwds[0])


def test_whisper_respects_custom_output_dir_flag_while_isolating_cwd(
    tmp_path, monkeypatch
):
    import os
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    wav_file = tmp_path / "custom_out.wav"
    wav_file.touch()

    mock_script = tmp_path / "whisper_stub_custom.py"
    _write_file_writing_whisper_stub(mock_script)

    for extra_flags in (
        ["--output_dir", str(tmp_path / "out_long")],
        ["-o", str(tmp_path / "out_short")],
        [f"--output_dir={tmp_path / 'out_eq'}"],
    ):
        target_dir = (
            extra_flags[1] if len(extra_flags) == 2 else extra_flags[0].split("=", 1)[1]
        )
        os.makedirs(target_dir, exist_ok=True)
        settings = _setup_stub_settings(tmp_path, monkeypatch, mock_script)
        settings.WHISPER_CMD = [sys.executable, "-u", str(mock_script), *extra_flags]

        captured: list[tuple[list[str], str | None]] = []

        def spy_spawn(cmd, *args, **kwargs):
            kwargs["sandbox"] = False
            captured.append((list(cmd), kwargs.get("cwd")))
            return real_spawn(cmd, *args, **kwargs)

        with patch(
            "app.core.env_helper.spawn_background_process", side_effect=spy_spawn
        ):
            text = AudioExtractor().extract(str(wav_file), settings=settings)

        assert "Confidential patient transcript" in text
        assert len(captured) == 1
        cmd, cwd = captured[0]
        assert cwd is not None
        assert os.path.basename(cwd).startswith("sortify_audio_")
        assert not os.path.exists(cwd)
        output_dir_flags = [
            a
            for a in cmd
            if a in ("--output_dir", "-o") or a.startswith(("--output_dir=", "-o="))
        ]
        assert len(output_dir_flags) == 1
        assert os.path.isfile(os.path.join(target_dir, "custom_out.txt"))


def test_whisper_cancellation_cleans_temp_dir_and_prevents_cwd_leak(
    tmp_path, monkeypatch
):
    import os
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    caller_cwd = tmp_path / "caller_cwd_cancel"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)

    wav_file = tmp_path / "cancel_leak.wav"
    wav_file.touch()

    mock_script = tmp_path / "whisper_stub_cancel.py"
    _write_file_writing_whisper_stub(mock_script, sleep_seconds=10.0)
    settings = _setup_stub_settings(tmp_path, monkeypatch, mock_script)

    cancel_requested = False

    def progress_cb(_pct):
        nonlocal cancel_requested
        cancel_requested = True

    captured_cwds: list[str] = []

    def spy_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        if kwargs.get("cwd"):
            captured_cwds.append(kwargs["cwd"])
        return real_spawn(cmd, *args, **kwargs)

    with patch("app.core.env_helper.spawn_background_process", side_effect=spy_spawn):
        text = AudioExtractor().extract(
            str(wav_file),
            settings=settings,
            progress_callback=progress_cb,
            cancel_check=lambda: cancel_requested,
        )

    assert text == "[STATUS:CANCELLED]"
    assert list(caller_cwd.iterdir()) == []
    assert len(captured_cwds) == 1
    assert not os.path.exists(captured_cwds[0])


def test_whisper_timeout_cleans_temp_dir_and_prevents_cwd_leak(tmp_path, monkeypatch):
    import os
    from unittest.mock import patch

    from app.core.env_helper import spawn_background_process as real_spawn

    caller_cwd = tmp_path / "caller_cwd_timeout"
    caller_cwd.mkdir()
    monkeypatch.chdir(caller_cwd)

    wav_file = tmp_path / "timeout_leak.wav"
    wav_file.touch()

    mock_script = tmp_path / "whisper_stub_timeout.py"
    _write_file_writing_whisper_stub(mock_script, sleep_seconds=10.0)
    settings = _setup_stub_settings(
        tmp_path, monkeypatch, mock_script, AUDIO_TIMEOUT=0.25
    )

    captured_cwds: list[str] = []

    def spy_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        if kwargs.get("cwd"):
            captured_cwds.append(kwargs["cwd"])
        return real_spawn(cmd, *args, **kwargs)

    with patch("app.core.env_helper.spawn_background_process", side_effect=spy_spawn):
        text = AudioExtractor().extract(str(wav_file), settings=settings)

    assert text == "[STATUS:TIMEOUT]"
    assert list(caller_cwd.iterdir()) == []
    assert len(captured_cwds) == 1
    assert not os.path.exists(captured_cwds[0])
