#!/opt/hermes/.venv/bin/python
"""Persistent, bounded social-video capture and processing queue."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid
from urllib.parse import urlsplit

from capture_errors import CODES, CaptureError, is_retryable

BASE = Path(__file__).resolve().parent
DEFAULT_ROOT = BASE.parent / 'social-video-work'
TERMINAL = {'completed', 'partial', 'blocked', 'failed'}
MAX_RETRYABLE_ATTEMPTS = 5      # retryable failures per phase before the item is failed
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 1800
# Only for exceptions and items saved before error codes existed.
LEGACY_BLOCK_WORDS = ('captcha', 'login', 'sign-in', 'access denied', 'request_blocked')


def backoff_seconds(attempt):
    """Delay before retry number `attempt` (1-based): 30 s, 60 s, 120 s, ... capped at 30 min."""
    return min(BACKOFF_BASE_SECONDS * 2 ** max(0, attempt - 1), BACKOFF_MAX_SECONDS)


def failure_code(exc):
    """Shared error code for an exception, or None when it carries none (legacy callers)."""
    if isinstance(exc, CaptureError):
        return exc.code
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return 'tracking_interrupted'
    return None


def legacy_code(error):
    """Code for an uncoded error message. This is the only place that searches message text."""
    lowered = str(error or '').lower()
    return 'blocked_access' if any(word in lowered for word in LEGACY_BLOCK_WORDS) else 'collector_failed'


def write_json(path, value):
    from extract_video_info import write_json_private
    write_json_private(Path(path), json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def platform_for(url):
    from extract_video_info import validate_social_url
    from youtube_urls import is_youtube_host, parse_youtube_url
    if is_youtube_host(urlsplit(url).hostname or ''):
        parse_youtube_url(url)
        return 'youtube'
    return validate_social_url(url)['platform']


class Workflow:
    def __init__(self, root=DEFAULT_ROOT):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def directory(self, item_id):
        if not re.fullmatch(r'[0-9a-f]{32}', item_id):
            raise ValueError('invalid work item ID')
        return self.root / item_id

    def status(self, item_id):
        return json.loads((self.directory(item_id) / 'item.json').read_text())

    def items(self):
        return [self.status(p.parent.name) for p in sorted(self.root.glob('*/item.json'))]

    def save(self, item, **changes):
        item.update(changes, updated_at=time.time())
        write_json(self.directory(item['id']) / 'item.json', item)
        return item

    def submit(self, urls, *, request_id=None, asr_python=None):
        request_id = request_id or uuid.uuid4().hex
        result = []
        # A request may be replayed after a lost response. Never reset existing work.
        with (self.root / 'submit.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for index, url in enumerate(urls):
                item_id = hashlib.sha256(f'{request_id}\0{index}'.encode()).hexdigest()[:32]
                directory = self.directory(item_id)
                if (directory / 'item.json').exists():
                    item = self.status(item_id)
                    if item['original_url'] != url or item.get('asr_python') != asr_python:
                        raise ValueError('request ID already belongs to different URLs')
                else:
                    directory.mkdir(mode=0o700, exist_ok=True)
                    if directory.is_symlink():
                        raise ValueError("work item directory must not be a symlink")
                    now = time.time()
                    item = {'schema_version': 1, 'id': item_id, 'request_id': request_id,
                            'original_url': url, 'canonical_url': None, 'platform': None,
                            'post_id': None, 'capture_job_id': None, 'processing_job_id': None,
                            'asr_python': asr_python, 'processing_requested': True, 'state': 'queued', 'error': None,
                            'created_at': now, 'updated_at': now, 'captured_at': None,
                            'processing_started_at': None, 'finished_at': None,
                            'error_code': None, 'retry_count': 0, 'retry_at': None,
                            'artifacts': {'capture': str(directory / 'capture.json'),
                                          'result': str(directory / 'result.json')}}
                    try:
                        item['platform'] = platform_for(url)
                    except ValueError as exc:
                        item.update(state='blocked', error=str(exc), error_code='unsupported', finished_at=now)
                    self.save(item)
                result.append(item)
        return result

    def retry(self, item_id):
        # Serialize retry with workers; completed work is immutable.
        with (self.root / 'worker.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            item = self.status(item_id)
            if item['state'] != 'completed':
                has_capture = Path(item['artifacts']['capture']).is_file()
                self.save(item, state='captured' if has_capture else 'queued', error=None, finished_at=None,
                          error_code=None, retry_count=0, retry_at=None,
                          capture_job_id=item['capture_job_id'] if has_capture else None,
                          previous_capture_job_ids=item.get('previous_capture_job_ids', []) +
                          ([item['capture_job_id']] if not has_capture and item['capture_job_id'] else []))
            return item

    def process_item(self, item_id, backend):
        item = self.status(item_id)
        if item['state'] in TERMINAL:
            return item
        if item.get('retry_at') and time.time() < float(item['retry_at']):
            return item  # backing off after a retryable failure
        try:
            timings = dict(item.get('timings') or {})
            if timings.get('queue_wait_seconds') is None and item.get('created_at') is not None:
                timings['queue_wait_seconds'] = round(max(0.0, time.time() - float(item['created_at'])), 3)
                self.save(item, timings=timings)
            capture_path = Path(item['artifacts']['capture'])
            if capture_path.is_file():
                capture = json.loads(capture_path.read_text())
            else:
                capture_started = time.monotonic()
                try:
                    capture = backend.capture(item, lambda **fields: self.save(item, **fields))
                finally:
                    timings = dict(item.get('timings') or {})
                    timings['capture_seconds'] = round(time.monotonic() - capture_started, 3)
                    self.save(item, timings=timings)
                write_json(capture_path, capture)
            artifacts = {**item['artifacts'], 'media': capture.get('file')}
            self.save(item, state='captured', canonical_url=capture.get('canonical_url') or capture.get('final_url'),
                      post_id=capture.get('post_id') or capture.get('video_id'), artifacts=artifacts,
                      captured_at=item['captured_at'] or time.time(), error=None,
                      error_code=None, retry_count=0, retry_at=None)
            # Persist the identity BEFORE starting analysis. Reconnect uses this same ID and paths.
            self.save(item, state='processing', processing_job_id=item['processing_job_id'] or item_id,
                      processing_started_at=item['processing_started_at'] or time.time())
            analysis_started = time.monotonic()
            try:
                result = backend.process(item)
            finally:
                timings = dict(item.get('timings') or {})
                timings['analysis_seconds'] = round(time.monotonic() - analysis_started, 3)
                self.save(item, timings=timings)
            write_json(item['artifacts']['result'], result)
            state = {'complete': 'completed', 'partial': 'partial', 'blocked': 'blocked'}.get(result.get('status'), 'failed')
            errors = [str(result[part].get('error')) for part in ('transcription', 'visual_analysis')
                      if isinstance(result.get(part), dict) and result[part].get('error')]
            timings = dict(item.get('timings') or {})
            if item.get('created_at') is not None:
                timings['workflow_total_seconds'] = round(max(0.0, time.time() - float(item['created_at'])), 3)
            code = result.get('error_code')
            return self.save(item, state=state, error=result.get('error') or '; '.join(errors) or None,
                             error_code=code if state in {'blocked', 'failed'} and code in CODES else None,
                             finished_at=time.time(), timings=timings)
        except Exception as exc:
            return self.fail_item(item, exc)

    def fail_item(self, item, exc):
        """Decide blocked, requeue-with-backoff, or failed from the error code.

        Access blocks stay visible and never retry. Retryable codes requeue with bounded
        exponential backoff stored on the item. Everything else is failed.
        """
        error = str(exc)
        code = failure_code(exc) or legacy_code(error)
        if code == 'blocked_access':
            return self.save(item, state='blocked', error=error, error_code=code, finished_at=time.time())
        if is_retryable(code):
            attempts = int(item.get('retry_count') or 0) + 1
            if attempts >= MAX_RETRYABLE_ATTEMPTS:
                return self.save(item, state='failed', error_code=code, retry_count=attempts, retry_at=None,
                                 error=f'Gave up after {attempts} attempts ({code}): {error}',
                                 finished_at=time.time())
            return self.save(item, state='queued', error_code=code, retry_count=attempts,
                             retry_at=time.time() + backoff_seconds(attempts),
                             error=('Tracking interrupted: ' + error) if code == 'tracking_interrupted' else error)
        return self.save(item, state='failed', error=error, error_code=code, finished_at=time.time())

    def run_pending(self, backend, limit=2):
        if not 1 <= limit <= 4:
            raise ValueError('concurrency must be between 1 and 4')
        with (self.root / 'worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            pending = [item for item in self.items() if item['state'] not in TERMINAL]
            with ThreadPoolExecutor(max_workers=limit) as pool:
                list(pool.map(lambda item: self.process_item(item['id'], backend), pending))

    def worker_active(self):
        with (self.root / 'worker.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True

    def report(self, item_id=None):
        active = self.worker_active()
        items = [self.status(item_id)] if item_id else self.items()
        for item in items:
            item['worker_active'] = active
            if not active and item['state'] not in TERMINAL:
                item['tracking_error'] = 'Worker is not running; use resume. Saved job IDs and artifacts are retained.'
                item['state'] = 'queued'  # queued for reconnect, never a false running claim
        return items

    def start(self, limit=2):
        log = (self.root / 'worker.log').open('a')
        try:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--root', str(self.root),
                              'worker', '--limit', str(limit)], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, start_new_session=True, close_fds=True)
        finally:
            log.close()


class Runtime:
    def __init__(self):
        import extract_video_info
        self.extractor = extract_video_info

    def capture(self, item, save):
        from capture_remote import CaptureClient
        # Every platform uses the capture service, so a saved capture_job_id is always a service job ID.
        client = CaptureClient(os.environ['VIDEO_CAPTURE_URL'])
        job_id = item['capture_job_id']
        if not job_id:
            record = client.submit(item['original_url'], platform=item['platform'])
            job_id = record['id']
            save(capture_job_id=job_id)
        # Existing validators still prove post identity, first-party origin, and decode.
        try:
            capture = (self.extractor._capture_youtube_url(item['original_url'], capture_job_id=job_id)
                    if item['platform'] == 'youtube' else
                    self.extractor._capture_social_url(item['original_url'], capture_job_id=job_id))
        except CaptureError:
            raise
        except RuntimeError as exc:
            raise self.coded_failure(client, job_id, exc)
        # Keep the source beyond the service's six-hour scratch lifetime. Never release another owner's pin.
        owner = 'workflow:' + item['id']
        client.pin(job_id, owner=owner)
        try:
            source = Path(capture['file'])
            target = Path(item['artifacts']['capture']).parent / source.name
            temporary = target.with_suffix('.retaining')
            if shutil.disk_usage(target.parent).free < source.stat().st_size + 256 * 1024 * 1024:
                raise CaptureError('insufficient_space', 'Insufficient disk space to retain captured media')
            shutil.copyfile(source, temporary)
            with temporary.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            expected = capture.get('sha256') or (capture.get('integrity') or {}).get('sha256')
            if not expected or digest != expected:
                temporary.unlink(missing_ok=True)
                raise CaptureError('verification_failed', 'Retained media does not match the trusted capture hash')
            temporary.replace(target)
            capture = {**capture, 'capture_media_path': str(source), 'file': str(target), 'pin_owner': owner}
            write_json(item['artifacts']['capture'], capture)
            return capture
        finally:
            client.unpin(job_id, owner=owner)
            if capture.get('pin_owner'):
                capture['pin_owner'] = None
                write_json(item['artifacts']['capture'], capture)

    @staticmethod
    def coded_failure(client, job_id, exc):
        """The extractor reports failures as plain text. Read the job's code from the service."""
        try:
            job = client.get(job_id)
        except Exception:
            return exc  # a failed lookup never replaces the capture's own error
        code = job.get('error_code')
        if job.get('status') in {'failed', 'cancelled', 'expired'} and code in CODES:
            coded = CaptureError(code, job.get('error') or str(exc))
            coded.__cause__ = exc
            return coded
        return exc

    def process(self, item):
        capture = json.loads(Path(item['artifacts']['capture']).read_text())
        # Reconcile only this work item's pin if cleanup was interrupted after retention.
        if capture.get('pin_owner'):
            from capture_remote import CaptureClient
            CaptureClient(os.environ['VIDEO_CAPTURE_URL']).unpin(item['capture_job_id'], owner='workflow:' + item['id'])
            capture['pin_owner'] = None
            write_json(item['artifacts']['capture'], capture)
        # Bind every resume to the captured bytes, before reusing any completed component.
        path = Path(capture['file'])
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        trusted = capture.get('sha256') or (capture.get('integrity') or {}).get('sha256')
        if not trusted or digest != trusted:
            raise RuntimeError('Captured source hash is missing or changed; processing stopped')
        return self.extractor.extract_video_info(item['original_url'], captured_source=capture,
                                                checkpoint=Path(item['artifacts']['result']),
                                                asr_python=Path(item['asr_python']) if item.get('asr_python') else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    sub = parser.add_subparsers(dest='command', required=True)
    submit = sub.add_parser('submit')
    submit.add_argument('urls', nargs='+')
    submit.add_argument('--request-id')
    submit.add_argument('--asr-python')
    submit.add_argument('--limit', type=int, choices=range(1, 5), default=2)
    for command in ('status', 'retry'):
        child = sub.add_parser(command)
        child.add_argument('item_id', **({'nargs': '?'} if command == 'status' else {}))
    for command in ('resume', 'worker'):
        child = sub.add_parser(command)
        child.add_argument('--limit', type=int, choices=range(1, 5), default=2)
    args = parser.parse_args(argv)
    workflow = Workflow(args.root)
    if args.command == 'submit':
        result = workflow.submit(args.urls, request_id=args.request_id, asr_python=args.asr_python)
        workflow.start(args.limit)
    elif args.command == 'status':
        result = workflow.report(args.item_id)
    elif args.command == 'retry':
        result = workflow.retry(args.item_id)
        workflow.start()
    elif args.command == 'resume':
        workflow.start(args.limit)
        result = workflow.report()
    else:
        # A single lock across every batch bounds concurrent capture and analysis globally.
        with (workflow.root / 'daemon.lock').open('a') as daemon:
            try:
                fcntl.flock(daemon, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            while True:
                workflow.run_pending(Runtime(), args.limit)
                time.sleep(1)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
