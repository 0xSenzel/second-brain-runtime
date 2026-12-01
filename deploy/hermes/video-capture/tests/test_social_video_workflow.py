import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from social_video_workflow import Workflow
from image_guard import require_hermes_image
require_hermes_image(__name__)


class Backend:
    def __init__(self):
        self.processed = []

    def capture(self, item, save):
        save(capture_job_id='capture-' + item['id'])
        return {'file': '/test/' + item['id'] + '.mp4', 'final_url': item['original_url'],
                'post_id': item['original_url'].rstrip('/').split('/')[-1]}

    def process(self, item):
        self.processed.append(item['id'])
        return {'status': 'complete', 'transcription': {'text': item['original_url']},
                'visual_analysis': {'status': 'complete'}}


class WorkflowTests(unittest.TestCase):
    def test_capture_continues_to_processing_and_survives_reopen(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(Path(root))
            item = workflow.submit(['https://www.douyin.com/video/123'], request_id='message-1')[0]
            backend = Backend()
            workflow.run_pending(backend)
            saved = Workflow(Path(root)).status(item['id'])
            self.assertEqual(saved['state'], 'completed')
            self.assertEqual(backend.processed, [item['id']])
            self.assertEqual(saved['capture_job_id'], 'capture-' + item['id'])
            self.assertTrue(saved['processing_job_id'])
            self.assertTrue(Path(saved['artifacts']['result']).is_file())


if __name__ == '__main__':
    unittest.main()

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workflow = Workflow(Path(self.tmp.name))
        self.urls = ['https://www.douyin.com/video/123', 'https://www.tiktok.com/@a/video/456',
                     'https://www.douyin.com/video/789']

    def test_simultaneous_links_are_bounded_and_results_stay_with_their_source(self):
        import threading
        barrier = threading.Barrier(2, timeout=5)
        mutex = threading.Lock()
        active = 0
        peak = 0
        class Concurrent(Backend):
            def process(inner, item):
                nonlocal active, peak
                with mutex:
                    active += 1
                    peak = max(peak, active)
                if item['original_url'] != self.urls[2]:
                    barrier.wait()
                result = super(Concurrent, inner).process(item)
                with mutex:
                    active -= 1
                return result
        items = self.workflow.submit(self.urls, request_id='batch')
        self.workflow.run_pending(Concurrent(), limit=2)
        self.assertEqual(peak, 2)
        paths = set()
        for item, url in zip(items, self.urls):
            saved = self.workflow.status(item['id'])
            paths.add(saved['artifacts']['result'])
            import json
            result = json.loads(Path(saved['artifacts']['result']).read_text())
            self.assertEqual(result['transcription']['text'], url)
            self.assertEqual(saved['state'], 'completed')
        self.assertEqual(len(paths), 3)

    def test_capture_and_processing_failures_do_not_cancel_other_links(self):
        class Failures(Backend):
            def capture(inner, item, save):
                if item['original_url'] == self.urls[0]:
                    raise RuntimeError('capture rejected')
                return super(Failures, inner).capture(item, save)
            def process(inner, item):
                if item['original_url'] == self.urls[1]:
                    raise RuntimeError('vision provider failed')
                return super(Failures, inner).process(item)
        items = self.workflow.submit(self.urls)
        self.workflow.run_pending(Failures())
        states = [self.workflow.status(i['id']) for i in items]
        self.assertEqual([i['state'] for i in states], ['failed', 'failed', 'completed'])
        self.assertEqual(states[0]['error'], 'capture rejected')
        self.assertEqual(states[1]['error'], 'vision provider failed')
        self.assertIsNone(states[0]['processing_job_id'])
        self.assertTrue(states[1]['processing_job_id'])

    def test_interrupted_capture_keeps_job_id_for_reconnect(self):
        class Interrupted(Backend):
            def capture(inner, item, save):
                save(capture_job_id='already-submitted')
                raise KeyboardInterrupt()
        item = self.workflow.submit(self.urls[:1])[0]
        with self.assertRaises(KeyboardInterrupt):
            self.workflow.run_pending(Interrupted())
        reopened = Workflow(self.workflow.root)
        report = reopened.report(item['id'])[0]
        self.assertEqual(report['capture_job_id'], 'already-submitted')
        self.assertEqual(report['state'], 'queued')
        self.assertIn('resume', report['tracking_error'])
        self.assertFalse(report['worker_active'])
        class Reconnect(Backend):
            def capture(inner, item, save):
                self.assertEqual(item['capture_job_id'], 'already-submitted')
                return {'file': '/test/123.mp4', 'post_id': '123'}
        reopened.run_pending(Reconnect())
        self.assertEqual(reopened.status(item['id'])['state'], 'completed')

    def test_interrupted_processing_reuses_capture_and_processing_identity(self):
        class Interrupted(Backend):
            def process(inner, item):
                raise KeyboardInterrupt()
        item = self.workflow.submit(self.urls[:1])[0]
        with self.assertRaises(KeyboardInterrupt):
            self.workflow.run_pending(Interrupted())
        before = self.workflow.status(item['id'])
        class Resume(Backend):
            def capture(inner, item, save):
                self.fail('resume must not capture again')
        self.workflow.run_pending(Resume())
        after = self.workflow.status(item['id'])
        self.assertEqual(after['state'], 'completed')
        self.assertEqual(after['processing_job_id'], before['processing_job_id'])
        self.assertEqual(after['capture_job_id'], before['capture_job_id'])

    def test_replay_and_retry_do_not_repeat_completed_work(self):
        backend = Backend()
        first = self.workflow.submit(self.urls, request_id='message')
        again = self.workflow.submit(self.urls, request_id='message')
        self.assertEqual([i['id'] for i in first], [i['id'] for i in again])
        self.workflow.run_pending(backend)
        self.workflow.retry(first[0]['id'])
        self.workflow.run_pending(backend)
        self.assertEqual(len(backend.processed), 3)
        with self.assertRaises(ValueError):
            self.workflow.submit(list(reversed(self.urls)), request_id='message')

    def test_failed_processing_retry_keeps_capture_and_exposes_partial(self):
        class Partial(Backend):
            def process(inner, item):
                return {'status': 'partial', 'transcription': {'status': 'complete', 'text': 'retained'},
                        'visual_analysis': {'status': 'failed', 'error': 'provider timeout'}}
        item = self.workflow.submit(self.urls[:1])[0]
        self.workflow.run_pending(Partial())
        self.assertEqual(self.workflow.status(item['id'])['state'], 'partial')
        self.workflow.retry(item['id'])
        class Resume(Backend):
            def capture(inner, item, save):
                self.fail('retry must use retained media')
        self.workflow.run_pending(Resume())
        self.assertEqual(self.workflow.status(item['id'])['state'], 'completed')

    def test_login_stop_and_invalid_link_remain_independent(self):
        class Login(Backend):
            def capture(inner, item, save):
                raise RuntimeError('captcha requires user action')
        items = self.workflow.submit([self.urls[0], 'https://example.org/video/123'])
        self.workflow.run_pending(Login())
        self.assertEqual([self.workflow.status(i['id'])['state'] for i in items], ['blocked', 'blocked'])

class ReplayTests(unittest.TestCase):
    def test_orphan_directory_from_interrupted_submission_can_be_replayed(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(Path(root))
            item = workflow.submit(['https://www.douyin.com/video/123'], request_id='orphan')[0]
            (workflow.directory(item['id']) / 'item.json').unlink()
            replay = workflow.submit(['https://www.douyin.com/video/123'], request_id='orphan')[0]
            self.assertEqual(replay['id'], item['id'])
            self.assertEqual(replay['state'], 'queued')

    def test_custom_asr_selection_is_retained_and_cannot_change_on_replay(self):
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(Path(root))
            item = workflow.submit(['https://www.douyin.com/video/123'], request_id='asr',
                                   asr_python='/approved/asr/python')[0]
            self.assertEqual(workflow.status(item['id'])['asr_python'], '/approved/asr/python')
            with self.assertRaises(ValueError):
                workflow.submit(['https://www.douyin.com/video/123'], request_id='asr',
                                asr_python='/other/python')

class TimeoutTests(unittest.TestCase):
    def test_tracking_timeout_keeps_capture_job_queued_for_resume(self):
        class TimedOut(Backend):
            def capture(inner, item, save):
                save(capture_job_id='persistent-capture')
                raise TimeoutError('status request timed out')
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(Path(root))
            item = workflow.submit(['https://www.douyin.com/video/123'])[0]
            workflow.run_pending(TimedOut())
            saved = workflow.status(item['id'])
            self.assertEqual(saved['state'], 'queued')
            self.assertEqual(saved['capture_job_id'], 'persistent-capture')
            self.assertIn('Tracking interrupted', saved['error'])
            self.assertIsNone(saved['finished_at'])


class TikTokTimeoutTests(unittest.TestCase):
    def test_tiktok_execution_timeout_requires_explicit_retry(self):
        calls = []
        class TimedOut(Backend):
            def capture(inner, item, save):
                calls.append(item['id'])
                save(capture_job_id=item['id'])
                raise RuntimeError('TikTok capture timed out before its retry budget completed')
        with tempfile.TemporaryDirectory() as root:
            workflow = Workflow(Path(root))
            item = workflow.submit(['https://www.tiktok.com/@a/video/456'])[0]
            workflow.run_pending(TimedOut())
            self.assertEqual(workflow.status(item['id'])['state'], 'failed')
            workflow.run_pending(TimedOut())
            self.assertEqual(calls, [item['id']])
