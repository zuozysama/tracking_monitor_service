import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from clients.media_client import MediaClient
from clients.media_routing import FRONT_CHANNEL, REAR_CHANNEL
from config.media_sources import gd_stream_sources, media_output_dir, PROJECT_ROOT
from config.settings import load_settings, settings
from store.collaboration_store import collaboration_store


class MediaConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "", "MEDIA_REAR_RTSP_URL": "",
                                          "MEDIA_OUTPUT_DIR": str(self.root / "media"), "MEDIA_RTSP_URL": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        collaboration_store.reset()

    def test_environment_overrides_yaml_and_blank_environment_preserves_yaml(self):
        config = self.root / "settings.yaml"
        config.write_text("external_services:\n  media:\n    front_rtsp_url: rtsp://yaml-front/3\n    rear_rtsp_url: rtsp://yaml-rear/3\n    output_dir: yaml-media\n", encoding="utf-8")
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "rtsp://env-front/3", "MEDIA_REAR_RTSP_URL": " "}):
            cfg = load_settings(str(config)).external_services.media
        self.assertEqual(cfg.front_rtsp_url, "rtsp://env-front/3")
        self.assertEqual(cfg.rear_rtsp_url, "rtsp://yaml-rear/3")
        self.assertEqual(cfg.output_dir, str(self.root / "media"))

    def test_missing_side_never_uses_legacy_or_other_side(self):
        client = MediaClient()
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "rtsp://front/3", "MEDIA_RTSP_URL": "rtsp://legacy/3"}), patch.object(settings.external_services.media, "rear_rtsp_url", ""):
            self.assertEqual(client._resolve_stream_url(FRONT_CHANNEL), "rtsp://front/3")
            self.assertIsNone(client._resolve_stream_url(REAR_CHANNEL))
            self.assertEqual(client._resolve_stream_url(), "rtsp://legacy/3")
            with patch.object(client, "_run_ffmpeg") as run:
                result = client.capture_photo("missing", channel_id=REAR_CHANNEL)
            self.assertEqual(result["reason"], "stream_url_missing")
            run.assert_not_called()

    def test_invalid_address_fails_without_credentials_in_error(self):
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "http://operator:secret@camera/3"}):
            result = MediaClient().capture_photo("invalid", channel_id=FRONT_CHANNEL)
        self.assertEqual(result["reason"], "source_configuration_error")
        self.assertNotIn("secret", json.dumps(result))

    def test_environment_paths_control_photo_and_video_without_client_override(self):
        client = MediaClient()
        configured = self.root / "custom evidence"
        commands = []
        def ffmpeg(command, timeout_sec=30):
            commands.append(command)
            Path(command[-1]).write_bytes(b"test-evidence")
            return True, ""
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "rtsp://front/3", "MEDIA_REAR_RTSP_URL": "rtsp://rear/3", "MEDIA_OUTPUT_DIR": str(configured)}), patch.object(client, "_run_ffmpeg", side_effect=ffmpeg):
            photo = client.capture_photo("task", channel_id=FRONT_CHANNEL)
            video = client.record_video("task", 1, channel_id=REAR_CHANNEL)
        self.assertTrue(photo["success"])
        self.assertTrue(video["success"])
        self.assertEqual(Path(photo["file_path"]).parent.resolve(), (configured / "task").resolve())
        self.assertEqual(Path(video["file_path"]).parent.resolve(), (configured / "task").resolve())
        self.assertEqual(commands[0][commands[0].index("-i") + 1], "rtsp://front/3")
        self.assertEqual(commands[1][commands[1].index("-i") + 1], "rtsp://rear/3")

    def test_invalid_directory_reports_storage_failure_before_ffmpeg(self):
        blocked = self.root / "a-file"
        blocked.write_text("not a directory", encoding="utf-8")
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": "rtsp://front/3", "MEDIA_OUTPUT_DIR": str(blocked)}), patch.object(MediaClient, "_run_ffmpeg") as run:
            result = MediaClient().capture_photo("task", channel_id=FRONT_CHANNEL)
        self.assertEqual(result["reason"], "storage_unavailable")
        run.assert_not_called()

    def test_relative_directory_is_anchored_to_project(self):
        name = "test-output/relative-media"
        with patch.dict(os.environ, {"MEDIA_OUTPUT_DIR": name}):
            result = media_output_dir()
        self.assertEqual(result, PROJECT_ROOT / name)

    def test_task_directory_cannot_escape_storage_root(self):
        with self.assertRaises(ValueError):
            MediaClient()._task_output_dir("../outside")

    def test_logs_and_failure_response_redact_credentials(self):
        url = "rtsp://operator:secret@front/3"
        with patch.dict(os.environ, {"MEDIA_FRONT_RTSP_URL": url}), patch.object(MediaClient, "_run_ffmpeg", return_value=(False, "Failed to open " + url)):
            result = MediaClient().capture_photo("failure", channel_id=FRONT_CHANNEL)
        serialized = json.dumps([result, collaboration_store.get_photo_logs()], default=str)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("operator", serialized)
        self.assertIn("***@front", serialized)


if __name__ == "__main__":
    unittest.main()
