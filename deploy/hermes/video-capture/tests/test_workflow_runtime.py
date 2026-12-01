"""Offline integration: real client, media decode, retained files, and provider boundary."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import extract_video_info as extractor
from social_video_workflow import Runtime, Workflow
from image_guard import require_hermes_image
require_hermes_image(__name__)


class RuntimeTests(unittest.TestCase):
    def test_real_capture_client_continues_through_decode_and_analysis_and_resumes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scripts = root / 'scripts'
            scripts.mkdir()
            client = scripts / 'capture-douyin.py'
            client.write_text(f'#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(SCRIPTS)!r})\nfrom capture_remote import main\nraise SystemExit(main())\n')
            client.chmod(0o700)
            media = root / 'cache' / 'videos' / ('a' * 32) / '123.mp4'
            media.parent.mkdir(parents=True)
            subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=320x180:rate=10:duration=12', '-f', 'lavfi', '-i',
                            'sine=frequency=440:duration=12', '-c:v', 'libx264', '-c:a', 'aac',
                            '-shortest', str(media)], check=True, capture_output=True)
            digest = hashlib.sha256(media.read_bytes()).hexdigest()
            url = 'https://www.douyin.com/video/123'
            capture = {'ok': True, 'status': 'complete', 'platform': 'douyin', 'kind': 'video',
                       'file': str(media), 'bytes': media.stat().st_size, 'final_url': url,
                       'post_id': '123', 'url': url, 'media_source_verified': True,
                       'post_metadata_verified': True, 'sha256': digest,
                       'post_metadata_source': {'scheme': 'https', 'host': 'www.douyin.com',
                                                'path': '/aweme/v1/web/aweme/detail'},
                       'source_verification': 'matched-aweme-detail-media-full-decode',
                       'media_source_field': 'play_addr_h264', 'media_source_scheme': 'https',
                       'media_download_scheme': 'https', 'media_source_host': 'v3.douyinvod.com',
                       'media_download_host': 'v3.douyinvod.com', 'duration_ms': 12000,
                       'integrity': {'full_decode': True, 'sha256': digest}, 'capture_job': 'a' * 32}
            requests = []
            lost_get = [2]
            lost_unpin = [True]
            pins = set()
            class Service(BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass
                def do_POST(self):
                    requests.append(self.path)
                    body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
                    if self.path.endswith('/pin'):
                        pins.add(body['owner'])
                    if self.path.endswith('/unpin'):
                        if lost_unpin[0]:
                            lost_unpin[0] = False
                            self.connection.shutdown(2)
                            self.connection.close()
                            return
                        pins.discard(body['owner'])
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'id': 'a' * 32, 'status': 'complete'}).encode())
                def do_GET(self):
                    if lost_get[0]:
                        lost_get[0] -= 1
                        if lost_get[0] == 0:
                            self.send_response(200)
                            self.send_header('Content-Length', '1000')
                            self.end_headers()
                            self.wfile.write(b'{"id":')
                            self.wfile.flush()
                        self.connection.shutdown(2)
                        self.connection.close()
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({'id': 'a' * 32, 'platform': capture['platform'], 'canonical_id': capture.get('video_id') or '123',
                                                 'url': url, 'status': 'complete', 'result': capture}).encode())
            service = ThreadingHTTPServer(('127.0.0.1', 0), Service)
            thread = threading.Thread(target=service.serve_forever, daemon=True)
            thread.start()
            calls = []
            def speech(path):
                self.assertTrue(Path(path).is_file())
                calls.append('speech')
                return {'success': True, 'transcript': 'fixture speech'}
            async def vision(path, prompt):
                self.assertTrue(Path(path).is_file())
                calls.append('vision')
                return {'success': True, 'analysis': 'The cells show a colored video test pattern.'}
            providers = lambda: (speech, vision, lambda: {'stt': {'provider': 'fixture'},
                                                          'vision': {'provider': 'fixture'}})
            route_patcher = patch.object(
                extractor,
                '_vision_route_plan',
                lambda *_: [{
                    'provider': 'fixture', 'model': None,
                    'reasoning_effort': None, 'mode': 'configured_tool'
                }],
            )
            route_patcher.start()
            self.addCleanup(route_patcher.stop)
            try:
                with patch.dict(os.environ, {'VIDEO_CAPTURE_URL': f'http://127.0.0.1:{service.server_port}'}), \
                     patch.object(extractor, 'BASE', scripts), \
                     patch.object(extractor, 'MEDIA_CACHE', root / 'cache' / 'videos'), \
                     patch.object(extractor, '_load_hermes_tools', providers):
                    workflow = Workflow(root / 'work')
                    item = workflow.submit([url], request_id='fixture-message')[0]
                    workflow.run_pending(Runtime())
                    saved = workflow.status(item['id'])
                    self.assertEqual(saved['state'], 'queued', saved['error'])
                    self.assertEqual(saved['capture_job_id'], 'a' * 32)
                    workflow.save(saved, retry_at=None)  # skip the retry backoff
                    workflow.run_pending(Runtime())
                    saved = workflow.status(item['id'])
                    self.assertEqual(saved['state'], 'queued', saved['error'])
                    self.assertEqual(saved['capture_job_id'], 'a' * 32)
                    workflow.save(saved, retry_at=None)  # skip the retry backoff
                    workflow.run_pending(Runtime())
                    saved = workflow.status(item['id'])
                    self.assertEqual(saved['state'], 'queued', saved['error'])
                    self.assertTrue(Path(saved['artifacts']['capture']).is_file())
                    self.assertEqual(pins, {'workflow:' + item['id']})
                    workflow.save(saved, retry_at=None)
                    workflow.run_pending(Runtime())
                    saved = workflow.status(item['id'])
                    self.assertEqual(saved['state'], 'completed', saved['error'])
                    self.assertEqual(pins, set())
                    retained = Path(saved['artifacts']['media'])
                    self.assertNotEqual(retained, media)
                    self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), digest)
                    result = json.loads(Path(saved['artifacts']['result']).read_text())
                    self.assertTrue(result['integrity']['full_decode'])
                    self.assertEqual(result['transcription']['text'], 'fixture speech')
                    self.assertEqual(result['visual_analysis']['status'], 'complete')
                    # Reconnect after scratch expiry: completed work makes no new provider/capture request.
                    media.unlink()
                    workflow.run_pending(Runtime())
                    self.assertEqual(calls, ['speech', 'vision'])
                    self.assertEqual(requests.count('/jobs'), 1)
                    # A direct extraction resume also reuses successful components from the same bytes.
                    captured = json.loads(Path(saved['artifacts']['capture']).read_text())
                    resumed = extractor.extract_video_info(url, captured_source=captured,
                                                            checkpoint=Path(saved['artifacts']['result']))
                    self.assertEqual(resumed['status'], 'complete')
                    self.assertEqual(calls, ['speech', 'vision'])
                    # A crash immediately after a checkpoint must preserve completed visual work.
                    original_write = extractor.write_json_private
                    def interrupted_write(path, data):
                        original_write(path, data)
                        raise KeyboardInterrupt()
                    with patch.object(extractor, 'write_json_private', interrupted_write):
                        with self.assertRaises(KeyboardInterrupt):
                            extractor.extract_video_info(url, captured_source=captured,
                                                         checkpoint=Path(saved['artifacts']['result']))
                    checkpoint = json.loads(Path(saved['artifacts']['result']).read_text())
                    self.assertEqual(checkpoint['visual_analysis']['status'], 'complete')
                    self.assertEqual(calls, ['speech', 'vision'])
                    # The service can reuse a video submitted through another valid YouTube URL form.
                    youtube_media = media.parent / 'abcdefghijk.mp4'
                    shutil.copyfile(retained, youtube_media)
                    shutil.copyfile(client, scripts / 'capture-youtube.py')
                    (scripts / 'capture-youtube.py').chmod(0o700)
                    url = 'https://youtu.be/abcdefghijk'
                    capture.update(platform='youtube', file=str(youtube_media), video_id='abcdefghijk',
                                   submitted_url=url, canonical_url='https://www.youtube.com/watch?v=abcdefghijk',
                                   availability='public', duration_s=12, media_duration_s=12, height=180,
                                   source_verification='matched-youtube-video-id-duration-full-audio-video-decode',
                                   integrity={'requested_video_id': 'abcdefghijk', 'extracted_video_id': 'abcdefghijk',
                                              'video_id_matches': True, 'full_audio_video_decode': True,
                                              'has_audio': True, 'has_video': True, 'duration_matches_metadata': True})
                    reused = extractor._capture_youtube_url('https://www.youtube.com/shorts/abcdefghijk',
                                                            capture_job_id='a' * 32)
                    self.assertEqual(reused['video_id'], 'abcdefghijk')
                    self.assertEqual(reused['submitted_url'], 'https://www.youtube.com/shorts/abcdefghijk')
                    # Changed media cannot reuse the checkpoint or reach a provider.
                    retained.write_bytes(b'changed bytes')
                    with self.assertRaisesRegex(RuntimeError, 'hash'):
                        Runtime().process(saved)
                    self.assertEqual(calls, ['speech', 'vision'])
            finally:
                service.shutdown()
                service.server_close()
                thread.join()


class SourceAlignmentRegressionTests(unittest.TestCase):
    CAPTION = (
        '以“输入选题，输出 AI 科普视频口播和分镜”为例，走一遍从需求、规范、'
        '架构，到测试、评估和部署监控的完整流程。'
    )
    ANCHOR = '输入选题，输出 AI 科普视频口播和分镜'
    FRAME_TEXT = (
        'Agent 项目搭建全流程；从需求与目标、项目架构、Tools、Skills、'
        'Prompt、测试评估，到部署与监控。'
    )
    TRANSCRIPT = (
        '我要做一个AI科普视频Agent，用户输入一个选题，先搜索资料，整理观点，'
        '生成口播稿，最后输出分镜。'
    )

    def make_visual(self, *, error=None, coverage='complete', batches=None, text=None):
        return {
            'status': 'unverified',
            'error': error,
            'text': self.FRAME_TEXT if text is None else text,
            'coverage': {'status': coverage},
            'sampled_frames': batches if batches is not None else [
                {'status': 'complete', 'text': self.FRAME_TEXT}
            ],
        }

    def test_missing_verbatim_caption_anchor_is_advisory(self):
        assessment = extractor.assess_visual_alignment(
            self.FRAME_TEXT, self.TRANSCRIPT, self.CAPTION, all_batches_ok=True
        )
        self.assertEqual(assessment['visual_status'], 'complete')
        self.assertEqual(assessment['visual_alignment']['status'], 'unverified')
        self.assertEqual(assessment['audio_alignment']['status'], 'unverified')
        self.assertIn('advisory', assessment['alignment_policy'])

    def test_exact_caption_anchor_match_is_preserved(self):
        result = extractor.check_source_alignment('输入选题输出AI科普视频口播和分镜', self.CAPTION)
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['matched_anchors'], [self.ANCHOR])

    def test_absent_caption_anchors_remain_unavailable(self):
        result = extractor.check_source_alignment('Agent project', 'A ten-step Agent project.')
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['anchors'], [])

    def test_incomplete_batches_remain_unverified(self):
        assessment = extractor.assess_visual_alignment(
            self.FRAME_TEXT, self.TRANSCRIPT, self.CAPTION, all_batches_ok=False
        )
        self.assertEqual(assessment['visual_status'], 'unverified')

    def test_visual_result_completes_all_successful_batches_without_alignment_error(self):
        result = extractor._visual_result(
            [{'status': 'complete', 'text': self.FRAME_TEXT}], 67,
            {'description': self.CAPTION}, self.TRANSCRIPT,
        )
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['coverage']['status'], 'complete')
        self.assertIsNone(result['error'])
        self.assertEqual(result['source_alignment']['visual_alignment']['status'], 'unverified')

    def test_finalizer_clears_stale_alignment_error(self):
        visual = self.make_visual(
            error='Frame-sample analysis did not fully pass source/topic verification.'
        )
        result = extractor._apply_visual_alignment(visual, {'description': self.CAPTION}, self.TRANSCRIPT)
        self.assertEqual(result['status'], 'complete')
        self.assertIsNone(result['error'])
        self.assertEqual(result['source_alignment']['visual_status'], 'complete')

    def test_mixed_batches_stay_unverified_even_with_exact_anchor(self):
        visual = self.make_visual(
            error='Vision request failed.', coverage='partial', text=self.ANCHOR,
            batches=[{'status': 'complete', 'text': self.ANCHOR},
                     {'status': 'failed', 'text': '', 'error': 'timeout'}],
        )
        result = extractor._apply_visual_alignment(visual, {'description': self.CAPTION}, self.TRANSCRIPT)
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['error'], 'Vision request failed.')
        self.assertEqual(result['source_alignment']['visual_alignment']['status'], 'complete')

    def test_empty_batches_stay_unverified(self):
        visual = self.make_visual(coverage='partial', batches=[], text='')
        result = extractor._apply_visual_alignment(visual, {'description': self.CAPTION}, '')
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['source_alignment']['visual_status'], 'unverified')
        self.assertEqual(result['error'], 'One or more frame-analysis batches did not complete.')

    def test_failed_coverage_cannot_leave_nested_visual_status_complete(self):
        visual = self.make_visual(
            error='Timeline visual check failed after sampling.', coverage='failed',
            batches=[{'status': 'complete', 'text': self.FRAME_TEXT}],
        )
        result = extractor._apply_visual_alignment(visual, {'description': self.CAPTION}, self.TRANSCRIPT)
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['coverage']['status'], 'failed')
        self.assertEqual(result['source_alignment']['visual_status'], 'unverified')
        self.assertEqual(result['error'], 'Timeline visual check failed after sampling.')

    def test_sampling_exception_after_cached_batches_keeps_nested_status_unverified(self):
        cached = [{'status': 'complete', 'text': self.FRAME_TEXT, 'batch': 1,
                   'start_s': 0, 'end_s': 10, 'frame_count': 2,
                   'timestamps_seconds': [0, 10]}]
        with patch.object(extractor, '_analyze_frame_sheets', side_effect=RuntimeError('sampling failed')):
            result = extractor._analyze_visual(
                lambda *_: None, Path('/unused/video.mp4'), {'duration_seconds': 10},
                {'description': self.CAPTION}, self.TRANSCRIPT, cached_batches=cached,
                cached_sample_count=2, defer_alignment=False,
            )
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(result['coverage']['status'], 'failed')
        self.assertEqual(result['source_alignment']['visual_status'], 'unverified')

