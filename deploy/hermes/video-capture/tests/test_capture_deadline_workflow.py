import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import capture_remote
import extract_video_info as extractor
from social_video_workflow import Runtime, Workflow
from image_guard import require_hermes_image
require_hermes_image(__name__)


class CaptureDeadlineTests(unittest.TestCase):
    def test_service_client_deadline_retains_job_for_reconnect(self):
        for url in ('https://www.douyin.com/video/123', 'https://youtu.be/abcdefghijk'):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                scripts = root / 'scripts'
                scripts.mkdir()
                for name in ('capture-douyin.py', 'capture-youtube.py'):
                    (scripts / name).touch()
                workflow = Workflow(root / 'work')
                item = workflow.submit([url])[0]
                with patch.dict(os.environ, {'VIDEO_CAPTURE_URL': 'http://127.0.0.1:8080'}), \
                     patch.object(capture_remote.CaptureClient, 'submit', return_value={'id': 'a' * 32}), \
                     patch.object(extractor, 'BASE', scripts), \
                     patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('capture-client', 3720)):
                    workflow.run_pending(Runtime())
                saved = workflow.status(item['id'])
                self.assertEqual(saved['state'], 'queued', saved['error'])
                self.assertEqual(saved['capture_job_id'], 'a' * 32)
                self.assertIsNone(saved['finished_at'])
