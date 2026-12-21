import os
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.core.extractor_strategies import AudioExtractor


def _consented_audio_settings(tmp_path, monkeypatch):
    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir(exist_ok=True)
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))
    return SimpleNamespace(AI_CONSENT_GRANTED=True)


def create_compliant_wav(path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)  # 16-bit PCM
        w.setframerate(16000)  # 16kHz
        w.writeframes(b"\x00" * 32000)  # 1 second of silence


def create_non_compliant_wav(path):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)  # 8-bit PCM (non-compliant)
        w.setframerate(8000)  # 8kHz (non-compliant)
        w.writeframes(b"\x00" * 8000)


def test_compliant_wav_bypasses_transcoding(tmp_path, monkeypatch):
    compliant_wav = tmp_path / "compliant.wav"
    create_compliant_wav(compliant_wav)

    extractor = AudioExtractor()

    # Mock spawn_background_process so we don't actually run Whisper
    mock_process = MagicMock()
    mock_process.stdout.readline.side_effect = ["Hello segment 1\n", ""]
    mock_process.returncode = 0

    with (
        patch(
            "app.core.env_helper.spawn_background_process", return_value=mock_process
        ) as mock_spawn,
        patch("shutil.which") as mock_which,
    ):
        text = extractor.extract(
            str(compliant_wav),
            settings=_consented_audio_settings(tmp_path, monkeypatch),
        )

        # Verification:
        # Since the WAV was compliant, shutil.which("ffmpeg") should NOT be called to find ffmpeg,
        # or at least no transcoding should occur.
        assert not mock_which.called

        # Whisper should be spawned with the original file path
        mock_spawn.assert_called_once()
        cmd_arg = mock_spawn.call_args[0][0]
        assert str(compliant_wav) in cmd_arg

        assert "Hello segment 1" in text


def test_non_compliant_mp3_transcoded_and_cleaned_up(tmp_path, monkeypatch):
    mp3_file = tmp_path / "test.mp3"
    with open(mp3_file, "wb") as f:
        f.write(b"fake mp3 audio content")

    extractor = AudioExtractor()

    mock_whisper = MagicMock()
    mock_whisper.stdout.readline.side_effect = ["Hello segment 1\n", ""]
    mock_whisper.returncode = 0

    ffmpeg_output_path = []

    def mock_spawn_background_process(cmd, **kwargs):
        if cmd[0] == "ffmpeg":
            # We expect: ['ffmpeg', '-y', '-i', str(mp3_file), '-acodec', 'pcm_s16le', '-ar', '16000', <temp_path>]
            assert cmd[1] == "-y"
            assert cmd[2] == "-i"
            assert cmd[3] == str(mp3_file)
            assert cmd[4] == "-acodec"
            assert cmd[5] == "pcm_s16le"
            assert cmd[6] == "-ar"
            assert cmd[7] == "16000"

            out_path = cmd[8]
            ffmpeg_output_path.append(out_path)
            # Create a compliant WAV at the output path so get_audio_duration and wave reading succeeds
            create_compliant_wav(out_path)

            proc = MagicMock()
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
            return proc
        return mock_whisper

    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(
            "app.core.env_helper.spawn_background_process",
            side_effect=mock_spawn_background_process,
        ) as mock_spawn,
    ):
        text = extractor.extract(
            str(mp3_file), settings=_consented_audio_settings(tmp_path, monkeypatch)
        )

        # Verification:
        # spawn_background_process should have been called twice (FFmpeg + Whisper)
        assert mock_spawn.call_count == 2
        assert len(ffmpeg_output_path) == 1
        temp_wav = ffmpeg_output_path[0]

        # Whisper should be run with the temporary WAV file and NOT the original MP3 file
        whisper_cmd_arg = mock_spawn.call_args_list[1][0][0]
        assert temp_wav in whisper_cmd_arg
        assert str(mp3_file) not in whisper_cmd_arg

        # The transcript is returned correctly
        assert "Hello segment 1" in text

        # The temporary WAV file MUST be cleaned up and deleted immediately
        assert not os.path.exists(temp_wav)


def test_non_compliant_wav_transcoded_and_cleaned_up(tmp_path, monkeypatch):
    non_compliant_wav = tmp_path / "non_compliant.wav"
    create_non_compliant_wav(non_compliant_wav)

    extractor = AudioExtractor()

    mock_whisper = MagicMock()
    mock_whisper.stdout.readline.side_effect = ["Hello segment 1\n", ""]
    mock_whisper.returncode = 0

    ffmpeg_output_path = []

    def mock_spawn_background_process(cmd, **kwargs):
        if cmd[0] == "ffmpeg":
            out_path = cmd[8]
            ffmpeg_output_path.append(out_path)
            create_compliant_wav(out_path)
            proc = MagicMock()
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
            return proc
        return mock_whisper

    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(
            "app.core.env_helper.spawn_background_process",
            side_effect=mock_spawn_background_process,
        ) as mock_spawn,
    ):
        text = extractor.extract(
            str(non_compliant_wav),
            settings=_consented_audio_settings(tmp_path, monkeypatch),
        )

        # Transcoding + transcription should have occurred
        assert mock_spawn.call_count == 2
        assert len(ffmpeg_output_path) == 1
        temp_wav = ffmpeg_output_path[0]

        # Whisper should run on the transcoded WAV file
        whisper_cmd_arg = mock_spawn.call_args_list[1][0][0]
        assert temp_wav in whisper_cmd_arg

        assert "Hello segment 1" in text

        # Temporary file is cleaned up
        assert not os.path.exists(temp_wav)


def test_ffmpeg_missing_returns_error(tmp_path, monkeypatch):
    mp3_file = tmp_path / "test.mp3"
    with open(mp3_file, "wb") as f:
        f.write(b"fake mp3 audio content")

    extractor = AudioExtractor()

    with (
        patch("shutil.which", return_value=None) as mock_which,
        patch("app.core.env_helper.spawn_background_process") as mock_spawn,
    ):
        text = extractor.extract(
            str(mp3_file), settings=_consented_audio_settings(tmp_path, monkeypatch)
        )

        mock_which.assert_called_once_with("ffmpeg")
        # Transcoding and transcription should not be run
        assert not mock_spawn.called
        assert "FFmpeg binary not found" in text


def test_transcoding_failure_returns_error(tmp_path, monkeypatch):
    mp3_file = tmp_path / "test.mp3"
    with open(mp3_file, "wb") as f:
        f.write(b"fake mp3 audio content")

    extractor = AudioExtractor()

    mock_ffmpeg = MagicMock()
    mock_ffmpeg.returncode = 1
    mock_ffmpeg.communicate.return_value = ("", "Error decoding audio stream")

    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch(
            "app.core.env_helper.spawn_background_process", return_value=mock_ffmpeg
        ) as mock_spawn,
    ):
        text = extractor.extract(
            str(mp3_file), settings=_consented_audio_settings(tmp_path, monkeypatch)
        )

        # Only FFmpeg should have been spawned; transcription should not run
        mock_spawn.assert_called_once()
        assert mock_spawn.call_args[0][0][0] == "ffmpeg"
        assert "FFmpeg transcoding failed" in text


def test_transcoded_mp3_isolates_ffmpeg_and_whisper_and_cleans_all_artifacts(
    tmp_path, monkeypatch
):
    import sys

    from app.core.env_helper import spawn_background_process as real_spawn

    caller_cwd = tmp_path / "caller_cwd"
    recordings = caller_cwd / "recordings"
    recordings.mkdir(parents=True)
    mp3_file = recordings / "meeting.mp3"
    mp3_file.write_bytes(b"fake mp3 audio content")
    monkeypatch.chdir(caller_cwd)

    whisper_stub = tmp_path / "whisper_mp3_stub.py"
    whisper_stub.write_text(
        """import pathlib
import sys

args = sys.argv[1:]
output_dir = "."
audio_path = None
value_flags = {"--output_format", "--device", "--model_dir", "--output_dir", "-o"}

i = 0
while i < len(args):
    arg = args[i]
    if arg in ("--output_dir", "-o") and i + 1 < len(args):
        output_dir = args[i + 1]
        i += 2
        continue
    if arg in value_flags and i + 1 < len(args):
        i += 2
        continue
    if not arg.startswith("-") and audio_path is None:
        audio_path = arg
    i += 1

audio_file = pathlib.Path(audio_path)
assert audio_file.is_file(), f"missing transcoded audio: {audio_path}"
out_file = pathlib.Path(output_dir) / f"{audio_file.stem}.txt"
out_file.write_text("Transcoded meeting notes\\n", encoding="utf-8")
print("[00:00.000 --> 00:02.000] Transcoded meeting notes", flush=True)
""",
        encoding="utf-8",
    )

    settings = _consented_audio_settings(tmp_path, monkeypatch)
    settings.WHISPER_CMD = [sys.executable, "-u", str(whisper_stub)]

    ffmpeg_cwds: list[str] = []
    whisper_cwds: list[str] = []
    transcoded_paths: list[str] = []

    def mock_spawn(cmd, *args, **kwargs):
        cwd = kwargs.get("cwd")
        if cmd[0] == "ffmpeg":
            assert cwd is not None
            assert os.path.basename(cwd).startswith("sortify_audio_")
            assert cmd[3] == str(mp3_file.resolve())
            out_path = cmd[8]
            assert os.path.dirname(out_path) == cwd
            ffmpeg_cwds.append(cwd)
            transcoded_paths.append(out_path)
            create_compliant_wav(out_path)

            proc = MagicMock()
            proc.communicate.return_value = ("", "")
            proc.returncode = 0
            return proc

        assert cwd is not None
        assert cwd == ffmpeg_cwds[0]
        assert "--output_dir" in cmd
        assert cmd[cmd.index("--output_dir") + 1] == cwd
        whisper_cwds.append(cwd)
        kwargs["sandbox"] = False
        return real_spawn(cmd, *args, **kwargs)

    rel_mp3 = os.path.join("recordings", "meeting.mp3")
    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("app.core.env_helper.spawn_background_process", side_effect=mock_spawn),
    ):
        text = AudioExtractor().extract(rel_mp3, settings=settings)

    assert "Transcoded meeting notes" in text
    assert len(ffmpeg_cwds) == 1
    assert len(whisper_cwds) == 1
    assert len(transcoded_paths) == 1

    work_dir = ffmpeg_cwds[0]
    assert not os.path.exists(transcoded_paths[0])
    assert not os.path.exists(work_dir)
    assert list(caller_cwd.glob("*.txt")) == []
    assert list(recordings.glob("*.txt")) == []
    assert [p.name for p in recordings.iterdir()] == ["meeting.mp3"]
