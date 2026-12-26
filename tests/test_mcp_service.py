import importlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from mcp_state import MCPError, State, ProcessLock
from test_web_export_inputs import make_video


SRT = '1\n00:00:00,123 --> 00:00:00,456\nFirst\n\n2\n00:00:00,400 --> 00:00:00,987\nSecond\n'


class ServiceFixture(unittest.TestCase):
    # Startup and final publication both revalidate paths on shared Windows disks.
    JOB_TIMEOUT = 30
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.media = self.root / 'media'
        self.media.mkdir()
        make_video(self.media / 'lesson.mp4')
        (self.media / 'lesson.srt').write_text(SRT, encoding='utf-8')
        (self.media / 'secret.txt').write_text('not media')
        self.state = State(self.root / 'state')
        self.root_id = self.state.configure(True, [self.media])['roots'][0]['id']
        self.api = importlib.import_module('mcp_service')
        self.service = self.api.Service(self.state)
        self.addCleanup(lambda: self.service.close())

    def assets(self):
        listed = self.service.call('list_media', {'root_id': self.root_id})
        return {a['name']: a['asset_id'] for a in listed['items']}

    def imported(self):
        assets = self.assets()
        return self.service.call('import_subtitle', {
            'media_id': assets['lesson.mp4'], 'subtitle_id': assets['lesson.srt'],
            'language': 'en', 'request_id': 'import-one'})

    def wait_job(self, id):
        # Export includes Windows safe publication/revalidation and can exceed
        # ten seconds on shared CI disks; keep a bounded wait with diagnostics.
        deadline = time.monotonic() + self.JOB_TIMEOUT
        while time.monotonic() < deadline:
            job = self.service.call('get_job', {'job_id': id})
            if job['state'] in ('succeeded', 'failed', 'cancelled', 'interrupted'):
                return job
            time.sleep(.01)
        self.fail(f'Job did not settle: {job!r}')


class ServiceTests(ServiceFixture):
    def test_unwritable_failure_record_does_not_stop_queue_or_replay(self):
        # The first job cannot save its failure, but the second still has a
        # normal, authorized job record. No native inference is needed.
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=object)
        request = {'asset_id': self.assets()['lesson.mp4'], 'request_id': 'failed-record'}
        started, release = threading.Event(), threading.Event()
        executed = []
        original_put = self.state._put

        def execute(job):
            executed.append(job['id'])
            if len(executed) == 1:
                started.set()
                release.wait(self.JOB_TIMEOUT)
                raise OSError('private source path')
            raise self.api.MCPError('INVALID_SUBTITLE', 'Second job processed.')

        def fail_first_record(kind, key, data):
            if kind == 'jobs' and executed and key == executed[0] and data['state'] in ('failed', 'interrupted'):
                raise OSError('private job path')
            original_put(kind, key, data)

        with patch.object(self.service, '_execute', side_effect=execute), \
             patch.object(self.state, '_put', side_effect=fail_first_record):
            first = self.service.call('start_transcription', request)
            try:
                self.assertTrue(started.wait(self.JOB_TIMEOUT))
                second = self.service.call('start_transcription', dict(request, request_id='next-record'))
            finally:
                release.set()
            self.assertEqual(self.wait_job(second['job_id'])['error']['code'], 'INVALID_SUBTITLE')
            status = self.service.call('get_job', first)
            self.assertEqual(status['state'], 'interrupted')
            self.assertNotIn('private', str(status))
            work = self.service.call('list_work', {'asset_id': request['asset_id']})
            item = next(w for w in work['items'] if w.get('job_id') == first['job_id'])
            self.assertEqual((item['state'], item['next_action']), ('interrupted', 'inspect_result'))
            self.assertEqual(self.service.call('cancel_job', first)['state'], 'interrupted')
            self.assertEqual(self.service.call('start_transcription', request), first)
            self.assertEqual(executed, [first['job_id'], second['job_id']])
            self.assertTrue(self.service._thread.is_alive())
        self.service.close()
        self.service = self.api.Service(self.state)
        self.assertEqual(self.service.call('get_job', first)['state'], 'interrupted')

    def test_stopped_worker_rejects_jobs_without_creating_queued_records(self):
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=object)
        request = {'asset_id': self.assets()['lesson.mp4'], 'request_id': 'no-worker'}
        stopped = threading.Thread(target=lambda: None)
        stopped.start()
        stopped.join()
        with patch.object(self.service, '_thread', stopped), self.assertRaises(MCPError) as failure:
            self.service.call('start_transcription', request)
        self.assertEqual(failure.exception.code, 'SERVICE_CLOSED')
        self.assertFalse(self.service.busy)
        self.assertEqual(self.state.records('jobs'), [])

    def test_error_after_durable_success_does_not_overwrite_result(self):
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=object)
        def published(job):
            with self.service._job_commit(job) as current:
                current.update(state='succeeded', stage='complete', result={'cue_count': 2})
            raise OSError('cleanup failed after commit')

        with patch.object(self.service, '_execute', side_effect=published):
            accepted = self.service.call('start_transcription',
                {'asset_id': self.assets()['lesson.mp4'], 'request_id': 'already-published'})
            deadline = time.monotonic() + self.JOB_TIMEOUT
            while self.service.busy and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(self.service.busy)
        result = self.service.call('get_job', accepted)
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['result']['cue_count'], 2)

    def test_diagnostic_records_code_location_without_exception_content(self):
        try:
            raise OSError('private subtitle text and C:/private/media.mp4')
        except OSError as error:
            diagnostic = self.api._failure_diagnostic(error)
        self.assertEqual(diagnostic['exception'], 'OSError')
        self.assertEqual(diagnostic['frames'][-1]['file'], 'test_mcp_service.py')
        self.assertNotIn('private subtitle', str(diagnostic))
        self.assertNotIn('C:/private', str(diagnostic))

    def test_validation_failure_keeps_model_and_identifies_bad_timestamp(self):
        class Fake:
            def __init__(self, **kwargs):
                self.model_size = kwargs['model_size']
                self.device = 'cpu'
                self.model_type = 'faster-whisper'
                self.last_output_language = 'zh-TW'
            def load_model(self, **kwargs): pass
            def run(self, path, **kwargs):
                target = Path(path).with_suffix('.srt')
                target.write_text('1\n00:00:01,000 --> 00:00:01,000\n測試\n', encoding='utf-8')
                return str(target)
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        job = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
            'settings': {'model': 'large-v3-turbo', 'device': 'cpu', 'force_zh_tw': True},
            'request_id': 'bad-timing'})
        result = self.wait_job(job['job_id'])
        self.assertEqual(result['state'], 'failed')
        self.assertIn('結束時間必須晚於開始時間', result['error']['message'])
        self.assertEqual(result['transcription_report']['transcription']['model'], 'large-v3-turbo')

    def test_general_mode_lists_direct_paths_without_changing_allowlist(self):
        self.state.configure(True, [], access_mode='general')
        listed = self.service.call('list_media', {'path': str(self.media)})
        self.assertEqual({i['name'] for i in listed['items']}, {'lesson.mp4', 'lesson.srt'})
        selected = self.service.call('list_media', {'path': str(self.media / 'lesson.mp4')})
        self.assertEqual([i['name'] for i in selected['items']], ['lesson.mp4'])
        self.assertEqual(self.state.policy()['roots'], [])
        assets = {i['name']: i['asset_id'] for i in listed['items']}
        result = self.service.call('import_subtitle', {'media_id': assets['lesson.mp4'],
            'subtitle_id': assets['lesson.srt'], 'language': 'en', 'request_id': 'general-import'})
        job = self.service.call('export_player', {'asset_id': assets['lesson.mp4'],
            'track_ids': [result['track_id']], 'request_id': 'general-export'})
        finished = self.wait_job(job['job_id'])
        self.assertEqual(finished['state'], 'succeeded', finished)
        from mcp_runtime import open_job_result
        opened = []
        open_job_result(self.state, job['job_id'], opener=opened.append)
        self.assertEqual(len(opened), 1)
        self.state.configure(True, [], access_mode='restricted')
        with self.assertRaises(MCPError):
            self.service.call('read_transcript', {'source_id': result['source_id']})
        with self.assertRaises(MCPError):
            self.service.call('list_media', {'path': str(self.media)})

    def test_direct_path_obeys_restricted_mode_and_rejects_unsafe_inputs(self):
        self.assertEqual(len(self.service.call('list_media', {'path': str(self.media)})['items']), 2)
        for args in ({}, {'path': str(self.root)}, {'path': 'relative.mp4'},
                     {'path': str(self.media / 'secret.txt')},
                     {'path': str(self.media), 'root_id': self.root_id}):
            with self.subTest(args=args), self.assertRaises(MCPError):
                self.service.call('list_media', args)
        self.state.configure(True, [], access_mode='general')
        link = self.root / 'linked'
        try:
            link.symlink_to(self.media, target_is_directory=True)
        except OSError:
            return  # Windows runners may not grant symlink creation.
        for path in (link, link / 'lesson.mp4'):
            with self.subTest(path=path), self.assertRaises(MCPError):
                self.service.call('list_media', {'path': str(path)})

    def test_general_locations_do_not_revive_after_reenable(self):
        self.state.configure(True, [], access_mode='general')
        item = self.service.call('list_media', {'path': str(self.media / 'lesson.mp4')})['items'][0]
        self.state.disable()
        self.state.configure(True, [], access_mode='general')
        with self.assertRaises(MCPError):
            self.service._asset(item['asset_id'])
        fresh = self.service.call('list_media', {'path': str(self.media / 'lesson.mp4')})['items'][0]
        self.service._asset(fresh['asset_id'])

    def test_listing_is_supported_bounded_relative_and_schema_rejects_internal_capability(self):
        self.assertEqual(set(self.assets()), {'lesson.mp4', 'lesson.srt'})
        with self.assertRaises(MCPError):
            self.service.call('list_media', {'root_id': self.root_id, 'admitted_generation': 1})
        self.assertNotIn(str(self.root), json.dumps(self.service.call('get_status', {})))
        with self.assertRaises(TypeError):
            self.api.TOOL_SCHEMAS['invented'] = {}

    def test_import_is_snapshot_paged_and_request_is_persistent(self):
        result = self.imported()
        self.assertIn('track_id', result)
        page = self.service.call('read_transcript', {'source_id': result['source_id'], 'limit': 1})
        self.assertEqual([(c['start'], c['end'], c['text']) for c in page['cues']],
                         [(.123, .456, 'First')])
        self.assertIsNotNone(page['next_cursor'])
        self.service.close()
        self.service = self.api.Service(self.state)
        self.assertEqual(self.imported(), result)
        with self.assertRaises(MCPError) as raised:
            self.service.call('import_subtitle', dict(media_id=self.assets()['lesson.mp4'],
                subtitle_id=self.assets()['lesson.srt'], language='fr', request_id='import-one'))
        self.assertEqual(raised.exception.code, 'REQUEST_CONFLICT')

    def test_concurrent_identical_imports_publish_one_source(self):
        from concurrent.futures import ThreadPoolExecutor
        assets = self.assets()
        arguments = {'media_id': assets['lesson.mp4'], 'subtitle_id': assets['lesson.srt'],
                     'request_id': 'concurrent-import'}
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.service.call('import_subtitle', arguments), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(len(self.state.records('sources')), 1)
        self.assertEqual(len(self.state.records('tracks')), 1)

    def test_live_service_owner_prevents_false_interruption_by_second_service(self):
        entered, release = threading.Event(), threading.Event()
        class Fake:
            def __init__(fake, **kwargs): pass
            def load_model(fake, **kwargs): pass
            def run(fake, path, **kwargs):
                entered.set()
                release.wait(self.JOB_TIMEOUT)
                return None
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        accepted = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                            'request_id': 'owner-job'})
        try:
            self.assertTrue(entered.wait(self.JOB_TIMEOUT))
            with self.assertRaises(MCPError) as raised:
                self.api.Service(self.state)
            self.assertEqual(raised.exception.code, 'SERVICE_BUSY')
            self.assertEqual(self.service.call('get_job', accepted)['state'], 'running')
        finally:
            release.set()
        self.wait_job(accepted['job_id'])

    def test_disabled_blocks_existing_content_and_revocation_blocks_sources(self):
        source = self.imported()
        self.state.configure(False, [self.media])
        for name, args in [('list_media', {'root_id': self.root_id}),
                           ('read_transcript', {'source_id': source['source_id']})]:
            with self.subTest(name=name), self.assertRaises(MCPError) as raised:
                self.service.call(name, args)
            self.assertEqual(raised.exception.code, 'MCP_DISABLED')
        self.state.configure(True, [])
        with self.assertRaises(MCPError) as raised:
            self.service.call('read_transcript', {'source_id': source['source_id']})
        self.assertEqual(raised.exception.code, 'ROOT_NOT_ALLOWED')

    def test_batch_settings_auto_default_legacy_manual_and_conflict(self):
        self.assertEqual(self.service._settings({})['model'], 'large-v3-turbo')
        self.assertEqual(self.service._settings({})['batch_mode'], 'auto')
        self.assertTrue(self.service._settings({})['batch_acceleration'])
        for device in ('mlx', 'mps'):
            self.assertFalse(self.service._settings({'device':device})['batch_acceleration'])
            self.assertTrue(self.service._settings({'device':device,'batch_acceleration':True})['batch_acceleration'])
        self.assertFalse(self.service._settings({'batch_acceleration':False})['batch_acceleration'])
        self.assertEqual(self.service._settings({'batch_size':8})['batch_mode'], 'manual')
        self.assertEqual(self.service._settings({'batch_mode':'manual'})['batch_size'], 4)
        with self.assertRaises(MCPError) as error:
            self.service._settings({'batch_mode':'auto','batch_size':8})
        self.assertEqual(error.exception.code, 'INVALID_ARGUMENT')
        self.assertIn('batch_size', str(error.exception))

    def test_explicit_and_saved_models_override_new_install_default(self):
        self.state.configure(True, [self.media], model='medium')
        self.assertEqual(self.service._settings({})['model'], 'medium')
        self.assertEqual(self.service._settings({'model':'large-v3'})['model'], 'large-v3')

    def test_status_lists_downloaded_models_for_each_backend_without_loading_or_downloading(self):
        cache = self.root / 'cache'
        snapshot = cache / 'models--Systran--faster-whisper-medium' / 'snapshots' / 'test'
        snapshot.mkdir(parents=True)
        for name in ('config.json', 'tokenizer.json', 'vocabulary.json'):
            (snapshot / name).write_text('{}')
        with (snapshot / 'model.bin').open('wb') as stream:
            stream.truncate(6 * 1024 * 1024)
        refs = snapshot.parent.parent / 'refs'
        refs.mkdir()
        (refs / 'main').write_text('test')
        partial = cache / 'models--Systran--faster-whisper-small' / 'refs'
        partial.mkdir(parents=True)
        (partial / 'main').write_text('partial')
        self.state.configure(True, [self.media], model='medium', device='cuda', cache_dir=str(cache))
        before = (snapshot / 'model.bin').stat()
        with patch('transcriber.download_model_with_progress', side_effect=AssertionError('must remain offline')):
            result = self.service.call('get_status', {})
        self.assertEqual(result['default_transcription'],
            {'model':'medium', 'device':'cuda', 'backend':'faster-whisper'})
        self.assertTrue(result['model_ready'])
        self.assertEqual(len(result['model_catalog']), 6)
        models = {row['model']: row for row in result['model_catalog']}
        self.assertEqual(models['medium']['backends']['faster-whisper'], {'status':'ready', 'downloaded':True})
        self.assertEqual(models['medium']['backends']['mlx-whisper'], {'status':'missing', 'downloaded':False})
        self.assertEqual(models['small']['backends']['faster-whisper']['status'], 'incomplete')
        self.assertFalse(models['tiny']['backends']['faster-whisper']['downloaded'])
        self.assertNotIn(str(self.root), json.dumps(result))
        after = (snapshot / 'model.bin').stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))

    def test_direct_model_folder_does_not_claim_every_size_is_downloaded(self):
        direct = self.root / 'direct-model'
        direct.mkdir()
        for name in ('config.json', 'tokenizer.json', 'vocabulary.json'):
            (direct / name).write_text('{}')
        with (direct / 'model.bin').open('wb') as stream:
            stream.truncate(6 * 1024 * 1024)
        self.state.configure(True, [self.media], model='medium', device='cpu', cache_dir=str(direct))
        rows = self.service.call('get_status', {})['model_catalog']
        ready = [r['model'] for r in rows if r['backends']['faster-whisper']['downloaded']]
        self.assertEqual(ready, ['medium'])
        unknown = next(r for r in rows if r['model'] == 'tiny')['backends']['faster-whisper']
        self.assertEqual(unknown, {'status':'unknown', 'downloaded':None})

    def test_model_catalog_keeps_access_errors_distinct_from_missing_and_disabled_does_not_scan(self):
        from types import SimpleNamespace
        with patch('transcriber.inspect_model_cache', return_value=SimpleNamespace(state='unavailable')) as inspect:
            result = self.service.call('get_status', {})
            self.assertEqual(result['model_error'], 'MODEL_ACCESS_ERROR')
            self.assertTrue(all(b['status'] == 'unavailable' and b['downloaded'] is None
                for r in result['model_catalog'] for b in r['backends'].values()))
            self.state.disable()
            inspect.reset_mock()
            disabled = self.service.call('get_status', {})
            inspect.assert_not_called()
            self.assertNotIn('model_catalog', disabled)

    def test_actual_transcription_model_is_reported_persisted_and_carried_to_export(self):
        class Fake:
            def __init__(fake, **kwargs):
                fake.model_size = 'medium'
                fake.device = 'cuda'
                fake.model_type = 'faster-whisper'
                fake.last_output_language = 'ja'
            def load_model(fake, **kwargs): pass
            def run(fake, path, **kwargs):
                output = Path(path).with_suffix('.srt')
                output.write_text(SRT)
                return str(output)
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        asset = self.assets()['lesson.mp4']
        accepted = self.service.call('start_transcription', dict(asset_id=asset,
            settings={'model':'small', 'device':'cpu'}, request_id='report-model'))
        finished = self.wait_job(accepted['job_id'])
        self.assertEqual(finished['state'], 'succeeded', finished)
        expected = {'model':'medium', 'device':'cuda', 'backend':'faster-whisper'}
        self.assertEqual(finished['result']['transcription'], expected)
        self.assertEqual(self.state.get('sources', finished['result']['source_id'])['transcription'], expected)
        self.assertEqual(self.state.get('sources', finished['result']['source_id'])['language'], 'ja')
        exported = self.service.call('export_player', dict(asset_id=asset,
            track_ids=[finished['result']['track_id']], request_id='report-export'))
        self.assertEqual(self.wait_job(exported['job_id'])['result']['transcriptions'], [expected])
        self.service.close()
        self.service = self.api.Service(self.state)
        self.assertEqual(self.service.call('get_job', accepted)['result']['transcription'], expected)

    def test_imported_subtitles_do_not_claim_a_transcription_model(self):
        imported = self.imported()
        self.assertNotIn('transcription', imported)
        self.assertNotIn('transcription', self.state.get('sources', imported['source_id']))

    def test_child_ipc_reports_loaded_engine_instead_of_requested_model(self):
        import sys
        from types import SimpleNamespace
        class Engine:
            model_size = 'large-v3-turbo'
            device = 'mlx'
            model_type = 'mlx-whisper'
            def __init__(self, **kwargs): pass
            def load_model(self, **kwargs): pass
            def run(self, path, **kwargs):
                return str(Path(path).with_suffix('.srt'))
        messages = []
        connection = SimpleNamespace(send_bytes=messages.append, close=lambda: None)
        module = SimpleNamespace(SubtitleTranscriber=Engine)
        with patch.dict(sys.modules, {'transcriber': module}), patch.object(self.api, '_ready'):
            self.api._child_run({'model':'small', 'device':'cpu'}, str(self.media / 'lesson.mp4'),
                                connection, threading.Event())
        result = json.loads(messages[-1])
        self.assertTrue(result['ok'])
        self.assertEqual(result['transcription'],
            {'model':'large-v3-turbo', 'device':'mlx', 'backend':'mlx-whisper'})

    def test_queued_auto_choice_and_effective_decision_are_persisted(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        class Fake:
            def __init__(fake, **kwargs): pass
            def load_model(fake, **kwargs): pass
            def run(fake, path, **kwargs):
                self.assertEqual(kwargs['batch_size'], 'auto')
                self.assertTrue(kwargs['batch_acceleration'])
                self.assertNotIn('batch_mode', kwargs)
                entered.set()
                release.wait(self.JOB_TIMEOUT)
                fake.last_batch_decision = {'requested_mode':'auto', 'effective_size':8, 'reason':'automatic',
                    'rationale':'Conservative cuda memory/core estimate: 8; not benchmarked'}
                output = Path(path).with_suffix('.srt')
                output.write_text(SRT)
                return str(output)
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        accepted = self.service.call('start_transcription', {'asset_id':self.assets()['lesson.mp4'], 'request_id':'auto-plan'})
        self.assertTrue(entered.wait(self.JOB_TIMEOUT))
        queued = self.state.get('jobs', accepted['job_id'])['arguments']['settings']
        self.assertEqual(queued['batch_mode'], 'auto')
        self.assertNotIn('batch_size', queued)
        release.set()
        job = self.wait_job(accepted['job_id'])
        self.assertEqual(job['state'], 'succeeded')
        self.assertEqual(job['result']['batch_decision'], {'requested_mode':'auto','effective_size':8,'reason':'automatic',
            'rationale':'Conservative cuda memory/core estimate: 8; not benchmarked'})
        self.assertEqual(self.state.get('jobs', accepted['job_id'])['result']['batch_decision'], job['result']['batch_decision'])

    def test_missing_model_fails_admission_without_queue_or_download(self):
        self.state.configure(True, [self.media], cache_dir=str(self.root / 'absent-model'))
        with self.assertRaises(MCPError) as raised:
            self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                       'request_id': 'missing-model'})
        self.assertEqual(raised.exception.code, 'MODEL_DOWNLOAD_REQUIRED')
        self.assertEqual(self.state.records('jobs'), [])

    def test_injected_transcriber_snapshot_queue_cancel_and_off_metadata(self):
        entered, release = threading.Event(), threading.Event()
        original = (self.media / 'lesson.mp4').read_bytes()
        class Fake:
            def __init__(fake, **kwargs): pass
            def load_model(fake, **kwargs): pass
            def run(fake, path, **kwargs):
                self.assertNotEqual(Path(path).parent, self.media)
                self.assertEqual(Path(path).read_bytes(), original)
                entered.set()
                release.wait(self.JOB_TIMEOUT)
                output = Path(path).with_suffix('.srt')
                output.write_text(SRT)
                return str(output)
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        self.addCleanup(release.set)
        first = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                        'request_id': 'fake-first'})
        self.assertTrue(entered.wait(self.JOB_TIMEOUT))
        self.assertTrue(self.service.busy)
        second = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                         'request_id': 'fake-second'})
        self.service.call('cancel_job', {'job_id': second['job_id']})
        self.service.call('cancel_job', {'job_id': first['job_id']})
        self.state.configure(False, [self.media])
        self.assertEqual(self.service.call('get_job', first)['state'], 'cancelling')
        release.set()
        self.assertEqual(self.wait_job(first['job_id'])['state'], 'cancelled')
        self.assertEqual(self.wait_job(second['job_id'])['state'], 'cancelled')
        # The worker persists the terminal job record before its finally block
        # releases the busy flag. Check both without assuming thread ordering.
        deadline = time.monotonic() + self.JOB_TIMEOUT
        while self.service.busy and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.service.busy, 'Worker stayed busy after both jobs were cancelled')
        self.assertEqual(self.state.records('sources'), [])

    def test_restart_marks_old_nonterminal_jobs_interrupted(self):
        self.state.put('jobs', 'abandoned', {'id': 'abandoned', 'state': 'running',
                       'kind': 'transcription', 'asset_id': self.assets()['lesson.mp4']})
        self.service.close()
        self.service = self.api.Service(self.state)
        result = self.service.call('get_job', {'job_id': 'abandoned'})
        self.assertEqual(result['state'], 'interrupted')
        self.assertEqual(result['error']['code'], 'JOB_INTERRUPTED')

    def test_durable_cancellation_from_other_idle_service_prevents_publication(self):
        entered, release = threading.Event(), threading.Event()
        class Fake:
            def __init__(fake, **kwargs): pass
            def load_model(fake, **kwargs): pass
            def run(fake, path, **kwargs):
                entered.set()
                release.wait(self.JOB_TIMEOUT)
                output = Path(path).with_suffix('.srt')
                output.write_text(SRT)
                return str(output)
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        other = self.api.Service(self.state)
        self.addCleanup(other.close)
        accepted = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                            'request_id': 'durable-cancel'})
        try:
            self.assertTrue(entered.wait(self.JOB_TIMEOUT))
            self.assertEqual(other.call('cancel_job', accepted)['state'], 'cancelling')
        finally:
            release.set()
        job = self.wait_job(accepted['job_id'])
        self.assertEqual(job['state'], 'cancelled', job)
        self.assertEqual(self.state.records('sources'), [])
        self.assertEqual(self.state.records('tracks'), [])

    def test_child_local_only_guard_sends_bounded_json_when_model_is_missing(self):
        import multiprocessing
        context = multiprocessing.get_context('spawn')
        read, write = context.Pipe(duplex=False)
        cancelled = context.Event()
        process = context.Process(target=self.api._inference_child,
            args=({'model': 'small', 'device': 'cpu', 'cache_dir': str(self.root / 'absent')},
                  str(self.root / 'unused.mp4'), write, cancelled, str(self.state.path)))
        process.start()
        write.close()
        try:
            self.assertTrue(read.poll(5))
            message = json.loads(read.recv_bytes(4096).decode('utf-8'))
            self.assertEqual(message, {'error': 'MODEL_DOWNLOAD_REQUIRED'})
        finally:
            process.join(5)
            self.assertFalse(process.is_alive())
            read.close()
            process.close()
        self.assertFalse((self.root / 'absent').exists())

    def test_local_loader_refuses_missing_cache_without_invoking_downloader(self):
        import transcriber
        with patch.object(transcriber, 'download_model_with_progress', side_effect=AssertionError('download called')):
            with self.assertRaises(MCPError) as raised:
                self.api._local_model_path('small', download_root=str(self.root / 'absent'))
        self.assertEqual(raised.exception.code, 'MODEL_DOWNLOAD_REQUIRED')

    def test_waiting_inference_lock_can_be_cancelled_without_releasing_gui_lock(self):
        class Fake:
            def __init__(fake, **kwargs): raise AssertionError('Inference must not start')
        self.service.close()
        self.service = self.api.Service(self.state, transcribe_factory=Fake)
        lock = ProcessLock(self.state.path / 'locks', 'inference')
        self.assertTrue(lock.acquire())
        try:
            accepted = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                                                                'request_id': 'wait-lock'})
            deadline = time.monotonic() + self.JOB_TIMEOUT
            while self.service.call('get_job', accepted)['state'] == 'queued' and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(self.service.call('get_job', accepted)['state'], 'preparing')
            time.sleep(.1)
            self.service.call('cancel_job', accepted)
            job = self.wait_job(accepted['job_id'])
            self.assertEqual(job['state'], 'cancelled')
            contender = ProcessLock(self.state.path / 'locks', 'inference')
            self.assertFalse(contender.acquire())
        finally:
            lock.release()

    def test_finish_disable_allows_admitted_work_but_root_removal_prevents_publication(self):
        for remove_root in (False, True):
            with self.subTest(remove_root=remove_root):
                entered, release = threading.Event(), threading.Event()
                class Fake:
                    def __init__(fake, **kwargs): pass
                    def load_model(fake, **kwargs): pass
                    def run(fake, path, **kwargs):
                        entered.set()
                        release.wait(self.JOB_TIMEOUT)
                        output = Path(path).with_suffix('.srt')
                        output.write_text(SRT)
                        return str(output)
                self.service.close()
                self.state.configure(True, [self.media])
                self.service = self.api.Service(self.state, transcribe_factory=Fake)
                accepted = self.service.call('start_transcription', {'asset_id': self.assets()['lesson.mp4'],
                    'request_id': 'finish-' + str(remove_root)})
                try:
                    self.assertTrue(entered.wait(self.JOB_TIMEOUT))
                    self.state.configure(False, [] if remove_root else [self.media], stop_mode='finish')
                finally:
                    release.set()
                job = self.wait_job(accepted['job_id'])
                self.assertEqual(job['state'], 'failed' if remove_root else 'succeeded', job)
                self.assertNotIn('result', job)
                if not remove_root:
                    self.state.configure(True, [self.media])
                    self.assertIn('source_id', self.service.call('get_job', accepted)['result'])


if __name__ == '__main__': unittest.main()
