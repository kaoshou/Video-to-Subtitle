"""Local MCP business tools, private translation drafts and a single job queue.

Importing this module does not import inference engines, start workers or create
storage. A broker owns one Service. A lifetime process lock prevents a second
worker owner from marking a live owner's jobs interrupted.
"""
import contextlib
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import queue
import secrets
import shutil
import stat
import threading
import time
from mcp_progress import ProgressEmitter, valid_progress
from mcp_outcomes import transcription_review, review_summary, track_review, player_inventory

from mcp_state import MCPError, ProcessLock, State, _private_directory, file_version, directory_identity
from mcp_translation import batches, render_srt, validate_batch, quality_report
from app_settings import DEFAULT_MODEL
from subtitle_languages import output_language
from mcp_projects import inspect_project, project_for_asset, build_project
from safe_files import SafeDirectory, StagedDirectory
from web_export import export_package, parse_subtitles
from web_export_model import ExportRequest, Metadata, SubtitleSource, canonical_language, validate_folder_name


from mcp_contracts import (TOOL_SCHEMAS, _validate, _schema, _ID, _REQUEST, _SETTINGS, _MEDIA,
                           _SUBTITLES, _TERMINAL, _MUTATING)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def _stream_hash(stream):
    before, digest, count = os.fstat(stream.fileno()), hashlib.sha256(), 0
    while True:
        chunk = stream.read(4 * 1024 * 1024)
        if not chunk:
            break
        count += len(chunk)
        if count > before.st_size:
            raise MCPError('SOURCE_CHANGED', 'Source changed during reading.')
        digest.update(chunk)
    after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or count != before.st_size:
        raise MCPError('SOURCE_CHANGED', 'Source changed during reading.')
    return digest.hexdigest()


def _failure_diagnostic(error):
    """Bounded code locations only: omit exception text, locals and user paths."""
    import traceback
    return {'exception': type(error).__name__,
            'frames': [{'file': Path(frame.filename).name, 'line': frame.lineno,
                        'function': frame.name}
                       for frame in traceback.extract_tb(error.__traceback__)[-8:]]}


def _ready(settings):
    from transcriber import inspect_model_cache
    status = inspect_model_cache(settings['model'], settings.get('cache_dir'), settings['device'])
    if status.state != 'ready':
        code = 'MODEL_ACCESS_ERROR' if status.state == 'unavailable' else 'MODEL_DOWNLOAD_REQUIRED'
        raise MCPError(code, 'Selected local model is unavailable; use the local model manager.')
    return status.path


def _local_model_path(model_size, download_root=None, device='cpu', **kwargs):
    """Child-only loader guard: the real download function is never called."""
    return _ready({'model': model_size, 'device': device, 'cache_dir': download_root})


def _inference_child(settings, media_path, connection, cancelled, state_path):
    """One model lifetime per process; only bounded primitive IPC is emitted."""
    # Engine diagnostics must never escape into the broker's protocol stream.
    with open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        from mcp_inference import child_residency
        residency = child_residency(state_path, cancelled)
        if residency is None:
            connection.close()
            return
        _child_run(settings, media_path, connection, cancelled)


def _child_run(settings, media_path, connection, cancelled):
    try:
        os.environ['HF_HUB_OFFLINE'] = '1'
        os.environ['TRANSFORMERS_OFFLINE'] = '1'
        import transcriber
        transcriber.download_model_with_progress = _local_model_path
        _ready(settings)
        engine = transcriber.SubtitleTranscriber(**_engine_settings(settings))
        result = _run_engine(engine, settings, media_path, cancelled.is_set,
                             lambda event: connection.send_bytes(json.dumps(dict(event, event='progress')).encode('utf-8')))
        # The output path is fixed server-side, never accepted from IPC.
        if result:
            output = Path(media_path).with_suffix('.srt')
            if Path(result) != output:
                raise MCPError('INVALID_SUBTITLE', 'Unexpected transcription output.')
        connection.send_bytes(json.dumps({'ok': bool(result), **_execution_report(engine, settings)}).encode('utf-8'))
    except MCPError as error:
        connection.send_bytes(json.dumps({'error': error.code}).encode('utf-8'))
    except Exception as error:
        connection.send_bytes(json.dumps({'error': 'TRANSCRIPTION_FAILED',
                                          'diagnostic': _failure_diagnostic(error)}).encode('utf-8'))
    finally:
        connection.close()


def _engine_settings(settings):
    return {'model_size': settings['model'], 'device': settings['device'],
            'download_root': settings.get('cache_dir'),
            'compute_type': 'float16' if settings['device'] == 'cuda' else 'int8'}


def _execution_report(engine, settings):
    """Capture the engine used by this job, never the GUI's later selection."""
    from batch_policy import decision_summary
    device = getattr(engine, 'device', settings['device'])
    return {'transcription': {
        'model': getattr(engine, 'model_size', settings['model']),
        'device': device,
        'backend': getattr(engine, 'model_type', 'mlx-whisper' if device in ('mlx', 'mps') else 'faster-whisper')},
        'output_language': output_language(getattr(engine, 'last_output_language', None) or
                                           settings.get('language'), task=settings.get('task', 'transcribe'),
                                           force_zh_tw=settings.get('force_zh_tw', False)),
        'review': getattr(engine, '_mcp_review', None),
        'batch_decision': decision_summary(getattr(engine, 'last_batch_decision', None))}


def _run_engine(engine, settings, media_path, cancelled, event_callback=None):
    progress = ProgressEmitter(event_callback or (lambda event: None))
    engine._mcp_review = None
    def reviewed(path, evidence):
        try:
            engine._mcp_review = transcription_review(path, Path(media_path).with_suffix('.srt'), evidence)
        except (OSError, ValueError, UnicodeError):
            # Annotation is advisory; core validates the actual subtitle next.
            engine._mcp_review = None
    # Only send events for clients that explicitly requested them.
    if event_callback:
        progress.stage('model')
    engine.load_model(cancel_check_callback=cancelled)
    if cancelled():
        return None
    options = {key: value for key, value in settings.items()
               if key in _SETTINGS and key not in ('model', 'device', 'language', 'batch_mode')}
    if settings.get('batch_mode') == 'auto':
        options['batch_size'] = 'auto'
    return engine.run(str(media_path), output_format='srt', cancel_check_callback=cancelled,
                      _tag_language=False, progress_callback=progress.progress,
                      stage_callback=progress.stage, review_callback=reviewed, **options)


class Service:
    def __init__(self, state: State, *, transcribe_factory=None):
        state.require_no_cleanup()
        self.state, self._factory = state, transcribe_factory
        self._guard, self._queue = threading.RLock(), queue.Queue()
        self._closed, self._stop = False, threading.Event()
        self._job_clocks = {}
        self._events, self._thread = {}, None
        self._unrecorded = set()
        self._owner = None
        # Read-only construction remains lazy when no old jobs exist.
        if any(j.get('state') not in _TERMINAL for j in state.records('jobs')):
            self._own_worker()

    def _own_worker(self):
        if self._owner is not None:
            return
        owner = ProcessLock(self.state.path / 'locks', 'service-owner')
        if not owner.acquire():
            raise MCPError('SERVICE_BUSY', 'Another local service owns the job queue.')
        self._owner = owner
        try:
            for old in self.state.records('jobs'):
                if old.get('state') not in _TERMINAL:
                    with self.state.mutation('jobs', old['id']) as job:
                        job.update(state='interrupted', finished_at=time.time(), elapsed_seconds=None,
                                   progress={'stage': job.get('stage', 'transcription'), 'fraction': None},
                                   error={'code': 'JOB_INTERRUPTED',
                                                             'message': 'Previous service stopped before completion.'})
        except BaseException:
            owner.release()
            self._owner = None
            raise

    @property
    def busy(self):
        with self._guard:
            return bool(self._events)

    def close(self):
        with self._guard:
            self._closed = True
            self._stop.set()
            for event in self._events.values():
                event.set()
            thread = self._thread
        if thread is not None:
            thread.join()  # Cooperative: never terminate native inference.
        if self._owner is not None:
            self._owner.release()
            self._owner = None

    def call(self, name: str, arguments: dict) -> dict:
        if name not in TOOL_SCHEMAS:
            raise MCPError('UNKNOWN_TOOL', 'Unknown local tool.')
        _validate(arguments, TOOL_SCHEMAS[name])
        with self._guard:
            if self._closed:
                raise MCPError('SERVICE_CLOSED', 'The local service has closed.')
            if name not in ('get_status', 'get_job', 'cancel_job'):
                self.state.require_enabled()
            if name in _MUTATING:
                return self._idempotent(name, arguments)
            return getattr(self, '_' + name)(**arguments)

    def _idempotent(self, name, arguments):
        key = _digest([name, arguments['request_id']])
        digest = _digest(arguments)
        # Separate guard from State's nonreentrant record lock. Pending is
        # durable before side effects; crash retries never execute them twice.
        with ProcessLock(self.state.path / 'locks', 'request-' + key):
            try:
                previous = self.state.get('requests', key)
            except MCPError as error:
                if error.code != 'NOT_FOUND':
                    raise
                previous = None
            if previous:
                if previous['digest'] != digest:
                    raise MCPError('REQUEST_CONFLICT', 'Request ID was already used for different arguments.')
                if previous.get('status') == 'done':
                    self._authorize_result(name, arguments)
                    return previous['result']
                if previous.get('error'):
                    raise MCPError(previous['error'], 'The original request failed; use a new request ID to retry.')
                raise MCPError('JOB_INTERRUPTED', 'The original request was interrupted; it will not be repeated automatically.')
            pending = {'id': key, 'tool': name, 'digest': digest, 'status': 'pending'}
            self.state.put('requests', key, pending)
            try:
                result = getattr(self, '_' + name)(**{k: v for k, v in arguments.items() if k != 'request_id'})
            except MCPError as error:
                self.state.put('requests', key, dict(pending, status='failed', error=error.code))
                raise
            self.state.put('requests', key, dict(pending, status='done', result=result))
            return result

    def _authorize_result(self, name, args):
        if name == 'import_subtitle':
            self._asset(args['media_id'])
            self._asset(args['subtitle_id'])
        elif 'asset_id' in args:
            self._asset(args['asset_id'])
        elif 'source_id' in args:
            self._source(args['source_id'])
        elif 'draft_id' in args:
            self._draft(args['draft_id'])

    def _asset(self, id, generation=None):
        asset = self.state.get('assets', id)
        with self.state.file(asset['root_id'], asset['relative'], admitted_generation=generation) as stream:
            if asset.get('version') != file_version(stream):
                raise MCPError('SOURCE_CHANGED', 'Asset changed; list and import the current file again.')
        return asset

    def _asset_hash(self, asset, generation=None):
        with self.state.file(asset['root_id'], asset['relative'], admitted_generation=generation) as stream:
            return _stream_hash(stream)

    def _source(self, id, generation=None):
        source = self.state.get('sources', id)
        self._asset(source['media_id'], generation)
        origin = self._asset(source['origin_id'], generation)
        if self._asset_hash(origin, generation) != source['origin_hash']:
            raise MCPError('SOURCE_CHANGED', 'Source changed; import or transcribe a new revision.')
        self._source_authorized(source, generation)
        return source

    def _source_authorized(self, source, generation=None):
        self._asset(source['media_id'], generation)
        self._asset(source['origin_id'], generation)

    def _draft(self, id):
        draft = self.state.get('drafts', id)
        return draft, self._source(draft['source_id'])

    def _get_status(self):
        policy = self.state.policy()
        result = {'version': 1, 'enabled': policy['enabled'],
                  'access_mode': policy.get('options', {}).get('access_mode', 'restricted'),
                  'roots': [{'id': r['id'], 'label': r['label']} for r in policy['roots']],
                  'jobs': [{'job_id': j['id'], 'state': j['state']} for j in self.state.records('jobs')]}
        if policy['enabled']:
            try:
                from mcp_models import backend_for, model_catalog
                settings = self._settings({})
                backend = backend_for(settings['device'])
                result['default_transcription'] = {'model': settings['model'], 'device': settings['device'], 'backend': backend}
                result['model_catalog'] = model_catalog(settings)
                selected = next(r for r in result['model_catalog'] if r['model'] == settings['model'])['backends'][backend]
                result['model_ready'] = selected['status'] == 'ready'
                if not result['model_ready']:
                    result['model_error'] = ('MODEL_ACCESS_ERROR' if selected['status'] in ('unavailable', 'unknown')
                                             else 'MODEL_DOWNLOAD_REQUIRED')
            except MCPError as error:
                result.update(model_ready=False, model_error=error.code)
        return result

    def _list_media(self, root_id=None, relative='', cursor=0, limit=100, path=None):
        if (root_id is None) == (path is None) or (path is not None and relative):
            raise MCPError('INVALID_ARGUMENT', 'Supply either path or root_id (with optional relative).')
        selected_name = None
        if path is not None:
            if not Path(path).is_absolute() or '..' in Path(path).parts:
                raise MCPError('UNSAFE_PATH', 'Use an absolute local path without parent traversal.')
            try:
                info = os.lstat(path)
            except OSError as error:
                raise MCPError('NOT_FOUND', 'The requested path is unavailable.') from error
            if stat.S_ISDIR(info.st_mode):
                root_id, relative = self.state.path_location(path)
            elif stat.S_ISREG(info.st_mode) and Path(path).suffix.lower() in _MEDIA | _SUBTITLES:
                selected_name = Path(path).name
                root_id, relative = self.state.path_location(str(Path(path).parent))
            else:
                raise MCPError('UNSAFE_PATH', 'Expected a regular supported media/subtitle file or directory.')
        candidates = []
        with self.state.directory(root_id, relative) as directory:
            with os.scandir(directory.fd if directory.fd is not None else directory.path) as entries:
                for index, entry in enumerate(entries):
                    if index >= 4096:
                        raise MCPError('LIST_LIMIT', 'Select a smaller media directory.')
                    suffix = Path(entry.name).suffix.lower()
                    if (selected_name is None or entry.name == selected_name) and suffix in _MEDIA | _SUBTITLES and stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                        candidates.append(entry.name)
        candidates.sort()
        items = []
        for name in candidates[cursor:cursor + limit]:
            rel = relative + '/' + name if relative else name
            with self.state.file(root_id, rel) as stream:
                version = file_version(stream)
            with self.state.directory(root_id, relative) as directory:
                project = inspect_project(directory, name) if Path(name).suffix.lower() in _MEDIA else None
            id = _digest([root_id, rel, version, project])
            record = {'id': id, 'root_id': root_id, 'relative': rel,
                      'version': version,
                      'kind': 'subtitle' if Path(name).suffix.lower() in _SUBTITLES else 'media'}
            if project is not None:
                record['project'] = project
            with ProcessLock(self.state.path / 'locks', 'policy'):
                with self.state.file(root_id, rel) as stream:
                    if file_version(stream) != version:
                        raise MCPError('SOURCE_CHANGED', 'Media changed during listing; list again.')
                    self.state.put('assets', id, record)
            item = {'asset_id': id, 'name': name, 'relative': rel, 'kind': record['kind']}
            if project is not None:
                item['project_type'] = project['type']
                item['project'] = {k: v for k, v in project.items() if k != 'files'}
            items.append(item)
        with ProcessLock(self.state.path / 'locks', 'policy'):
            with self.state.directory(root_id, relative):
                return {'items': items, 'next_cursor': cursor + limit if cursor + limit < len(candidates) else None}

    def _read_subtitle(self, stream, suffix):
        raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise MCPError('INVALID_SUBTITLE', 'Subtitle exceeds the 2 MiB input limit.')
        try:
            cues = parse_subtitles(raw.decode('utf-8-sig'), suffix, 'subtitle')
        except UnicodeError as error:
            raise MCPError('INVALID_SUBTITLE', '字幕不是有效的 UTF-8 編碼。') from error
        except ValueError as error:
            # Parser diagnostics contain a fixed filename, line and reason,
            # never the source path or subtitle text.
            raise MCPError('INVALID_SUBTITLE', str(error)) from error
        for cue in cues:
            cue['cue_id'] = secrets.token_hex(16)
        return raw, cues

    def _save_source(self, media_id, origin_id, origin_hash, cues, language, source_text, transcription=None, review=None):
        id, track_id = secrets.token_hex(16), secrets.token_hex(16)
        source = {'id': id, 'revision': origin_hash, 'media_id': media_id,
                  'origin_id': origin_id, 'origin_hash': origin_hash, 'cues': cues, 'language': language}
        if transcription is not None:
            source['transcription'] = transcription
        if review is not None:
            source['review'] = review
        self.state.put('sources', id, source)
        self.state.put('tracks', track_id, {'id': track_id, 'source_id': id, 'revision': origin_hash,
                                          'media_id': media_id, 'language': language, 'complete': True,
                                          'text': source_text, 'review_status': 'original'})
        result = {'source_id': id, 'revision': origin_hash, 'track_id': track_id, 'cue_count': len(cues),
                  'language': language, 'review': review_summary(review)}
        if transcription is not None:
            result['transcription'] = transcription
        return result

    def _import_subtitle(self, media_id, subtitle_id, language='und'):
        language = self._language(language)
        media, subtitle = self._asset(media_id), self._asset(subtitle_id)
        if media['kind'] != 'media' or subtitle['kind'] != 'subtitle':
            raise MCPError('INVALID_ARGUMENT', 'Expected media and subtitle asset IDs.')
        with self.state.file(subtitle['root_id'], subtitle['relative']) as stream:
            raw, cues = self._read_subtitle(stream, Path(subtitle['relative']).suffix)
        version, text = hashlib.sha256(raw).hexdigest(), render_srt(cues)
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._asset(media_id)
            self._asset(subtitle_id)
            return self._save_source(media_id, subtitle_id, version, cues, language, text)

    @staticmethod
    def _language(value):
        try:
            return canonical_language(value)
        except ValueError as error:
            raise MCPError('INVALID_ARGUMENT', 'Invalid language code.') from error

    def _read_transcript(self, source_id, cursor=0, limit=50, search=''):
        source = self._source(source_id)
        cues, size, next_cursor = [], 0, None
        for index in range(cursor, len(source['cues'])):
            cue = source['cues'][index]
            if search and search.casefold() not in cue['text'].casefold():
                continue
            if len(cue['text']) > 8000:
                raise MCPError('INVALID_SUBTITLE', 'A cue exceeds the response limit; reduce the source cue size.')
            if len(cues) >= limit or size + len(cue['text']) > 8000:
                next_cursor = index
                break
            cues.append(cue)
            size += len(cue['text'])
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._source_authorized(source)
            return {'source_id': source_id, 'revision': source['revision'], 'cues': cues, 'next_cursor': next_cursor}

    def _prepare_translation(self, source_id, revision, language, glossary='', style='', glossary_terms=None):
        source, language = self._source(source_id), self._language(language)
        if revision != source['revision']:
            raise MCPError('REVISION_CONFLICT', 'Source revision does not match.')
        terms, seen = [], {}
        for term in glossary_terms or []:
            source_term, target_term = term['source'].strip(), term['target'].strip()
            if not source_term or not target_term:
                raise MCPError('INVALID_ARGUMENT', 'Glossary source and target cannot be blank.')
            key = source_term.casefold()
            if key in seen and seen[key] != target_term:
                raise MCPError('INVALID_ARGUMENT', 'Conflicting glossary targets for one source term.')
            if key not in seen:
                terms.append({'source': source_term, 'target': target_term})
            seen[key] = target_term
        id = secrets.token_hex(16)
        draft = {'id': id, 'source_id': source_id, 'revision': revision, 'language': language,
                 'glossary': glossary, 'glossary_terms': terms, 'style': style,
                 'batches': batches(source['cues']), 'translations': {}}
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._source_authorized(source)
            self.state.put('drafts', id, draft)
        return {'draft_id': id, 'revision': revision, 'language': language,
                'batches': [{'batch_id': b['batch_id'], 'cue_count': len(b['cue_ids'])} for b in draft['batches']]}

    def _list_translation_drafts(self, source_id, language, cursor=0, limit=25):
        source, language = self._source(source_id), self._language(language)
        drafts = [d for d in self.state.records('drafts') if d['source_id'] == source_id and d['language'] == language]
        items, size = [], 0
        for draft in drafts[cursor:cursor + limit]:
            complete = [b['batch_id'] for b in draft['batches'] if all(c in draft['translations'] for c in b['cue_ids'])]
            item = {'draft_id': draft['id'], 'revision': draft['revision'], 'language': language,
                          'completed_batches': complete,
                          'missing_batches': [b['batch_id'] for b in draft['batches'] if b['batch_id'] not in complete],
                          'track_id': draft.get('track_id')}
            item_size = len(json.dumps(item).encode('utf-8'))
            if size + item_size > 128 * 1024:
                if not items:
                    raise MCPError('STORAGE_LIMIT', 'Draft batch metadata exceeds the response bound.')
                break
            items.append(item)
            size += item_size
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._source_authorized(source)
            next_index = cursor + len(items)
            return {'items': items, 'next_cursor': next_index if next_index < len(drafts) else None}

    @staticmethod
    def _batch(draft, batch_id):
        batch = next((b for b in draft['batches'] if b['batch_id'] == batch_id), None)
        if batch is None:
            raise MCPError('NOT_FOUND', 'Unknown translation batch.')
        return batch

    def _list_work(self, asset_id, cursor=0, limit=20):
        self._asset(asset_id)
        sources, validity, hashes = {}, {}, {}
        items = []
        for source in self.state.records('sources'):
            if source['media_id'] != asset_id:
                continue
            try:
                origin = self._asset(source['origin_id'])
                if origin['id'] not in hashes:
                    hashes[origin['id']] = self._asset_hash(origin)
                valid = hashes[origin['id']] == source['origin_hash']
            except MCPError as error:
                if error.code == 'SOURCE_CHANGED':
                    valid = False
                elif error.code in ('ROOT_NOT_ALLOWED', 'UNSAFE_PATH', 'NOT_FOUND'):
                    continue  # Do not disclose work whose origin is no longer authorized.
                else:
                    raise
            sources[source['id']] = source
            validity[source['id']] = valid
            items.append({'kind': 'source', 'source_id': source['id'], 'revision': source['revision'],
                          'language': source['language'], 'cue_count': len(source['cues']), 'revision_valid': valid,
                          'next_action': 'translate_or_export' if valid else 'reimport_source'})
        for draft in self.state.records('drafts'):
            if draft['source_id'] not in sources:
                continue
            valid = validity[draft['source_id']] and draft['revision'] == sources[draft['source_id']]['revision']
            complete = sum(all(c in draft['translations'] for c in b['cue_ids']) for b in draft['batches'])
            missing = len(draft['batches']) - complete
            items.append({'kind': 'translation', 'draft_id': draft['id'], 'source_id': draft['source_id'],
                          'revision': draft['revision'], 'language': draft['language'], 'revision_valid': valid,
                          'completed_batches': complete, 'missing_batches': missing, 'track_id': draft.get('track_id'),
                          'next_action': 'reimport_source' if not valid else 'export_track' if draft.get('track_id')
                          else 'resume_translation' if missing else 'finalize_translation'})
        for job in self.state.records('jobs'):
            if job.get('asset_id') != asset_id:
                continue
            state = self._reported_state(job)
            items.append({'kind': 'job', 'job_id': job['id'], 'job_type': job.get('kind'), 'state': state,
                          'source_id': job.get('result', {}).get('source_id'),
                          'next_action': 'inspect_result' if state == 'succeeded' or state != job['state'] else
                          'restart_with_new_request_id' if state in ('failed', 'interrupted', 'cancelled') else 'poll_job'})
        tracks_by_source = {}
        for track in self.state.records('tracks'):
            if track.get('source_id') in sources and track.get('complete'):
                tracks_by_source.setdefault(track['source_id'], []).append(track['id'])
        for item in items:
            if item['kind'] == 'source':
                available = tracks_by_source.get(item['source_id'], []) if item['revision_valid'] else []
                item.update(track_ids=available[:32], tracks_truncated=len(available) > 32)
        items.sort(key=lambda item: (item['kind'], item.get('source_id') or '',
                                    item.get('draft_id') or item.get('job_id') or ''))
        selected, size = [], 0
        for item in items[cursor:cursor + limit]:
            item_size = len(json.dumps(item).encode('utf-8'))
            if size + item_size > 128 * 1024:
                break
            selected.append(item)
            size += item_size
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._asset(asset_id)
            for source in sources.values():
                try:
                    self._asset(source['origin_id'])
                except MCPError as error:
                    if error.code != 'SOURCE_CHANGED':
                        raise
            next_cursor = cursor + len(selected)
            return {'asset_id': asset_id, 'items': selected,
                    'next_cursor': next_cursor if next_cursor < len(items) else None,
                    'inference_resume_supported': False}

    def _get_translation_batch(self, draft_id, batch_id):
        draft, source = self._draft(draft_id)
        batch = self._batch(draft, batch_id)
        cues = [cue for cue in source['cues'] if cue['cue_id'] in batch['cue_ids']]
        first = source['cues'].index(cues[0])
        last = source['cues'].index(cues[-1])
        def context(candidates):
            result, size = [], 0
            for cue in candidates:
                if size + len(cue['text']) > 2000:
                    break
                result.append({'cue_id': cue['cue_id'], 'text': cue['text']})
                size += len(cue['text'])
            return result
        result = {'draft_id': draft_id, 'batch_id': batch_id, 'revision': draft['revision'],
                'language': draft['language'], 'glossary': draft['glossary'], 'style': draft['style'],
                'glossary_terms': draft.get('glossary_terms', []),
                'cues': [{'cue_id': cue['cue_id'], 'text': cue['text']} for cue in cues],
                'context_before': context(source['cues'][max(0, first - 2):first]),
                'context_after': context(source['cues'][last + 1:last + 3]),
                'context_role': 'read_only_not_for_translation',
                'complete': all(c['cue_id'] in draft['translations'] for c in cues)}
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._source_authorized(source)
            return result

    def _submit_translation_batch(self, draft_id, batch_id, revision, translations):
        with ProcessLock(self.state.path / 'locks', 'record-drafts-' + draft_id):
            draft = self.state.get('drafts', draft_id)
            if not draft:
                raise MCPError('NOT_FOUND', 'Unknown translation draft.')
            source = self._source(draft['source_id'])
            if revision != draft['revision'] or revision != source['revision']:
                raise MCPError('REVISION_CONFLICT', 'Source revision does not match.')
            if draft.get('track_id'):
                raise MCPError('REVISION_CONFLICT', 'Finalized translation is immutable.')
            batch = self._batch(draft, batch_id)
            validated = validate_batch(batch, translations)
            with ProcessLock(self.state.path / 'locks', 'policy'):
                self._source_authorized(source)
                draft['translations'].update(validated)
                self.state._put('drafts', draft_id, draft)
        return {'accepted': True, 'batch_id': batch_id}

    def _finalize_translation(self, draft_id):
        with ProcessLock(self.state.path / 'locks', 'record-drafts-' + draft_id):
            draft = self.state.get('drafts', draft_id)
            if not draft:
                raise MCPError('NOT_FOUND', 'Unknown translation draft.')
            source = self._source(draft['source_id'])
            if draft.get('track_id'):
                with ProcessLock(self.state.path / 'locks', 'policy'):
                    self._source_authorized(source)
                    track = self.state.get('tracks', draft['track_id'])
                    return {'track_id': draft['track_id'], 'language': draft['language'], 'complete': True,
                            'review_status': 'ai_translation_needs_review',
                            **({'review': track['review']} if track.get('review') else {})}
            text = render_srt(source['cues'], draft['translations'])
            review = quality_report(source['cues'], draft['translations'], source['language'],
                                    draft['language'], draft.get('glossary_terms', []))
            track_id = secrets.token_hex(16)
            self._source(source['id'])
            # configure() uses this same lock. Keep the final root checks and
            # content publication in one policy transaction; hashing stays
            # outside so a large source cannot delay local policy changes.
            with ProcessLock(self.state.path / 'locks', 'policy'):
                self._asset(source['media_id'])
                self._asset(source['origin_id'])
                self.state.put('tracks', track_id, {'id': track_id, 'source_id': source['id'],
                               'revision': source['revision'], 'media_id': source['media_id'],
                               'language': draft['language'], 'complete': True, 'text': text,
                               'draft_id': draft_id, 'review': review,
                               'review_status': 'ai_translation_needs_review'})
                draft['track_id'] = track_id
                self.state._put('drafts', draft_id, draft)
        return {'track_id': track_id, 'language': draft['language'], 'complete': True,
                'review': review,
                'review_status': 'ai_translation_needs_review'}

    def _read_review(self, track_id, cursor=0, limit=50):
        track = self.state.get('tracks', track_id)
        source = self._source(track['source_id'])
        if track.get('draft_id'):
            draft, _ = self._draft(track['draft_id'])
            report = quality_report(source['cues'], draft['translations'], source['language'],
                                    track['language'], draft.get('glossary_terms', []), cursor=cursor, limit=limit)
        else:
            report = dict(review_summary(track_review(track, source)), items=[], next_cursor=None,
                          details_available=False)
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._source_authorized(source)
            return dict(report, track_id=track_id, language=track['language'], revision=source['revision'])

    def _settings(self, settings):
        policy = self.state.policy().get('options', {})
        result = {'model': policy.get('model', DEFAULT_MODEL), 'device': policy.get('device', 'cpu'), **settings}
        result.setdefault('batch_acceleration', result['device'] not in ('mlx', 'mps'))
        _validate({k: v for k, v in result.items() if k in _SETTINGS}, _schema(_SETTINGS))
        result.setdefault('batch_mode', 'manual' if 'batch_size' in result else 'auto')
        if result['batch_mode'] == 'auto' and 'batch_size' in result:
            raise MCPError('INVALID_ARGUMENT', 'batch_mode auto cannot include batch_size; omit batch_size or choose manual.')
        if result['batch_mode'] == 'manual':
            result.setdefault('batch_size', 4)
        cache = policy.get('cache_dir') or policy.get('model_cache_dir') or policy.get('cache')
        if cache:
            result['cache_dir'] = cache
        result['language'] = self._language(result.get('language', 'und'))
        return result

    def _admit(self, kind, asset_id, arguments):
        if self._thread is not None and not self._thread.is_alive():
            raise MCPError('SERVICE_CLOSED', 'The worker stopped. Restart the local service before submitting jobs.')
        self._own_worker()
        if len(self._events) >= 16:
            raise MCPError('QUEUE_FULL', 'At most 16 accepted jobs may be pending.')
        asset = self._asset(asset_id)
        relative_parent = Path(asset['relative']).parent
        relative = '' if relative_parent == Path('.') else relative_parent.as_posix()
        with self.state.directory(asset['root_id'], relative) as parent:
            if shutil.disk_usage(parent.path).free < 64 * 1024 * 1024:
                raise MCPError('DISK_FULL', 'Insufficient free space beside the media.')
        id = secrets.token_hex(16)
        with ProcessLock(self.state.path / 'locks', 'policy'):
            policy = self.state.require_enabled()
            self._asset(asset_id)
            job = {'id': id, 'kind': kind, 'asset_id': asset_id, 'state': 'queued',
                   'created_at': time.time(),
                   'generation': policy['generation'], 'arguments': arguments, 'input_version': asset['version']}
            self.state.put('jobs', id, job)
        self._events[id] = threading.Event()
        self._queue.put(id)
        if self._thread is None:
            self._thread = threading.Thread(target=self._worker, name='mcp-jobs', daemon=True)
            self._thread.start()
        return {'job_id': id}

    def _start_transcription(self, asset_id, settings=None):
        asset = self._asset(asset_id)
        if asset['kind'] != 'media':
            raise MCPError('INVALID_ARGUMENT', 'Expected a media asset.')
        settings = self._settings(settings or {})
        if self._factory is None:
            _ready(settings)
        plan = self._transcription_plan(asset, settings, 'ready' if self._factory is None else 'unknown')
        return self._admit('transcription', asset_id, {'settings': settings, 'execution_plan': plan})

    def _transcription_plan(self, asset, settings, status):
        project = project_for_asset(self.state, asset)
        parent = Path(asset['relative']).parent
        with self.state.directory(asset['root_id'], '' if parent == Path('.') else parent.as_posix()) as directory:
            output_parent = str(directory.path)
        blockers = ([] if status == 'ready' else ['MODEL_ACCESS_ERROR' if status in ('unknown', 'unavailable')
                                                else 'MODEL_DOWNLOAD_REQUIRED'])
        return {'settings': {k: v for k, v in settings.items() if k in _SETTINGS},
                'model_status': status, 'can_start': not blockers, 'blockers': blockers,
                'source_name': Path(asset['relative']).name, 'output_parent': output_parent,
                'output_mode': 'private_subtitle_then_new_player_folder_beside_source',
                'project_type': project['type'], 'hardware_verified': False}

    def _preview_transcription(self, asset_id, settings=None):
        from transcriber import inspect_model_cache
        asset = self._asset(asset_id)
        if asset['kind'] != 'media':
            raise MCPError('INVALID_ARGUMENT', 'Expected a media asset.')
        settings = self._settings(settings or {})
        status = inspect_model_cache(settings['model'], settings.get('cache_dir'), settings['device'])
        plan = self._transcription_plan(asset, settings, status.state)
        with ProcessLock(self.state.path / 'locks', 'policy'):
            self._asset(asset_id)
            return plan

    def _tracks(self, asset_id, track_ids, generation=None):
        if len(set(track_ids)) != len(track_ids):
            raise MCPError('INVALID_ARGUMENT', 'Track IDs must be unique.')
        tracks, languages = [], set()
        for id in track_ids:
            track = self.state.get('tracks', id)
            if not track.get('complete'):
                raise MCPError('TRANSLATION_INCOMPLETE', 'Requested track is incomplete.')
            if track['media_id'] != asset_id or track['language'] in languages:
                raise MCPError('INVALID_ARGUMENT', 'Tracks must belong to this media and have unique languages.')
            self._source(track['source_id'], generation)
            languages.add(track['language'])
            tracks.append(track)
        return tracks

    def _export_player(self, asset_id, track_ids, title=None, default_subtitle=None, player_type='auto',
                       output_format='html', completion_threshold=None, report_score=None):
        if (completion_threshold is not None or report_score is not None) and output_format != 'scorm12':
            raise MCPError('INVALID_ARGUMENT', 'completion_threshold and report_score require output_format=scorm12.')
        asset = self._asset(asset_id)
        if Path(asset['relative']).suffix.lower() != '.mp4':
            raise MCPError('INVALID_ARGUMENT', 'Player export requires an MP4 asset.')
        project = project_for_asset(self.state, asset)
        selected = project['type'] if player_type == 'auto' else player_type
        if output_format == 'scorm12' and selected == 'opencam':
            raise MCPError('PROJECT_TYPE_MISMATCH', 'SCORM supports MP4 or EverCam. Use HTML to preserve OpenCam.')
        if selected != 'mp4' and selected != project['type']:
            raise MCPError('PROJECT_TYPE_MISMATCH', 'Requested player type does not match the detected project.')
        tracks = self._tracks(asset_id, track_ids)
        default = 'off' if default_subtitle == 'off' else self._language(default_subtitle or tracks[0]['language'])
        if default != 'off' and default not in {t['language'] for t in tracks}:
            raise MCPError('TRANSLATION_INCOMPLETE', 'Requested default language is not a complete selected track.')
        return self._admit('export', asset_id, {'track_ids': track_ids, 'title': title,
                                               'default_subtitle': default, 'player_type': selected,
                                               'output_format': output_format,
                                               'report_score': report_score is True,
                                               'completion_threshold': completion_threshold})

    def _reported_state(self, job):
        # A terminal record may already have been published before an I/O
        # error. Never contradict it or replay a possibly completed export.
        if job['id'] in self._unrecorded and job['state'] not in _TERMINAL:
            return 'interrupted'
        return job['state']

    def _get_job(self, job_id):
        job = self.state.get('jobs', job_id)
        if self._reported_state(job) != job['state']:
            return {'job_id': job_id, 'state': 'interrupted',
                    'error': {'code': 'JOB_INTERRUPTED',
                              'message': 'Could not save final job status. Check local storage and existing output before retrying.'}}
        result = {k: job[k] for k in ('state', 'stage', 'error', 'progress', 'created_at',
                                    'started_at', 'finished_at', 'elapsed_seconds', 'worker_diagnostic') if k in job}
        result['job_id'] = job_id
        with ProcessLock(self.state.path / 'locks', 'policy'):
            if self.state.policy()['enabled'] and ('result' in job or job.get('arguments', {}).get('execution_plan')):
                try:
                    self._asset(job['asset_id'])
                except MCPError as error:
                    if error.code not in ('ROOT_NOT_ALLOWED', 'SOURCE_CHANGED', 'UNSAFE_PATH', 'MCP_DISABLED'):
                        raise
                else:
                    if job.get('arguments', {}).get('execution_plan'):
                        result['execution_plan'] = job['arguments']['execution_plan']
                    if 'result' in job:
                        result['result'] = job['result']
                    if 'transcription_report' in job:
                        result['transcription_report'] = job['transcription_report']
        return result

    def _cancel_job(self, job_id):
        if job_id in self._unrecorded:
            job = self.state.get('jobs', job_id)
            return {'job_id': job_id, 'state': self._reported_state(job)}
        result = self.state.cancel_job(job_id)
        if result['state'] == 'cancelling' and job_id in self._events:
            self._events[job_id].set()
        return result

    def _checkpoint(self, job):
        current = self.state.get('jobs', job['id'])
        if (self._stop.is_set() or self._events[job['id']].is_set() or
                current.get('cancel_requested')):
            raise MCPError('CANCELLED', 'Job cancellation was requested.')
        asset = self._asset(job['asset_id'], job['generation'])
        if job.get('input_version') != asset.get('version'):
            raise MCPError('SOURCE_CHANGED', 'Admitted input changed; submit a new job.')
        return asset

    def _update_job(self, id, **values):
        with self.state.mutation('jobs', id) as record:
            if not record:
                raise MCPError('NOT_FOUND', 'Missing job record.')
            if record['state'] in _TERMINAL:
                return
            if record.get('cancel_requested') and values.get('state') not in _TERMINAL:
                values['state'] = 'cancelling'
            if 'stage' in values and values['stage'] != record.get('stage') and 'progress' not in values:
                values['progress'] = {'stage': values['stage'], 'fraction': None}
            record.update(values)
            if record.get('state') in _TERMINAL:
                self._finish_timing(record)

    def _finish_timing(self, record):
        record.setdefault('finished_at', time.time())
        clock = self._job_clocks.get(record['id'])
        if clock is not None:
            record['elapsed_seconds'] = round(max(0., time.monotonic() - clock), 3)
        if record['state'] == 'succeeded':
            record['progress'] = {'stage': 'complete', 'fraction': 1.0}
            if 'result' in record:
                record['result']['elapsed_seconds'] = record.get('elapsed_seconds')

    def _job_progress(self, job):
        def update(event):
            self._checkpoint(job)
            self._update_job(job['id'], stage=event['stage'], progress=event)
        return ProgressEmitter(update)

    @contextlib.contextmanager
    def _job_commit(self, job):
        """Lock order: request/service guard -> job/draft record -> policy ->
        leaf source/track records -> namespace. Cancellation takes job record;
        policy changes take policy only. No hash/copy/inference under policy.
        Publish and terminal success are one serializable transaction.
        """
        with ProcessLock(self.state.path / 'locks', 'record-jobs-' + job['id']):
            with ProcessLock(self.state.path / 'locks', 'policy'):
                self._checkpoint(job)
                current = self.state.get('jobs', job['id'])
                yield current
                if current.get('state') in _TERMINAL:
                    self._finish_timing(current)
                self.state._put('jobs', job['id'], current)

    def _worker(self):
        while True:
            try:
                id = self._queue.get(timeout=.05)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            try:
                job = self.state.get('jobs', id)
                self._checkpoint(job)
                self._update_job(id, state='preparing', stage='snapshot')
                lock = ProcessLock(self.state.path / 'locks', 'inference')
                try:
                    if not lock.acquire(blocking=True, cancelled=lambda: self._cancelled(job)):
                        raise MCPError('CANCELLED', 'Job cancelled while waiting for inference.')
                    self._checkpoint(job)
                    self._job_clocks[id] = time.monotonic()
                    self._update_job(id, started_at=time.time())
                    self._execute(job)
                finally:
                    lock.release()
            except Exception as error:
                try:
                    if isinstance(error, MCPError):
                        self._update_job(id, state='cancelled' if error.code == 'CANCELLED' else 'failed',
                                         error={'code': error.code, 'message': str(error)})
                    else:
                        self._update_job(id, state='failed', error={'code': 'JOB_FAILED',
                                                                  'message': 'Local job failed (' + type(error).__name__ + ').',
                                                                  'diagnostic': _failure_diagnostic(error)})
                except Exception:
                    # A second failure while persisting the error must not kill
                    # the sole worker. Startup reconciles stale records on disk.
                    with self._guard:
                        self._unrecorded.add(id)
            finally:
                with self._guard:
                    self._events.pop(id, None)
                    self._job_clocks.pop(id, None)
                self._queue.task_done()

    @contextlib.contextmanager
    def _workspace(self, id):
        with _private_directory(self.state.path / 'workspaces' / id, create=True) as directory:
            yield directory

    def _execute(self, job):
        asset = self._checkpoint(job)
        progress = self._job_progress(job)
        progress.stage('snapshot')
        with self._workspace(job['id']) as workspace:
            suffix = Path(asset['relative']).suffix.lower()
            with StagedDirectory(workspace) as snapshot:
                with self.state.file(asset['root_id'], asset['relative'], admitted_generation=job['generation']) as source:
                    size = os.fstat(source.fileno()).st_size
                    snapshot.copy_from(source, 'media' + suffix, progress=lambda n: progress.progress(n / size if size else 1.),
                                       cancelled=lambda: self._cancelled(job))
                folder = snapshot.publish('input')
            media = folder / ('media' + suffix)
            with SafeDirectory(folder) as directory, directory.open_read(media.name) as stream:
                version = _stream_hash(stream)
            self._checkpoint(job)
            self._update_job(job['id'], state='running', stage=job['kind'])
            if job['kind'] == 'transcription':
                report = self._transcribe(job, media)
                # Keep verified execution metadata even if validation or
                # registration fails after the recognizer has finished.
                self._update_job(job['id'], transcription_report=report)
                self._checkpoint(job)
                if self._asset_hash(asset, job['generation']) != version:
                    raise MCPError('SOURCE_CHANGED', 'Media changed during transcription.')
                self._update_job(job['id'], state='validating', stage='subtitle')
                with SafeDirectory(folder) as directory, directory.open_read(media.with_suffix('.srt').name) as stream:
                    _, cues = self._read_subtitle(stream, '.srt')
                text = render_srt(cues)
                self._checkpoint(job)
                self._update_job(job['id'], state='publishing')
                with self._job_commit(job) as current:
                    result = self._save_source(job['asset_id'], job['asset_id'], version, cues,
                                               report['output_language'], text, report['transcription'], report.get('review'))
                    result['source_name'] = Path(asset['relative']).name
                    if report['batch_decision'] is not None:
                        result['batch_decision'] = report['batch_decision']
                    current.update(state='succeeded', stage='complete', result=result)
            else:
                self._export(job, asset, media, workspace, version)

    def _cancelled(self, job):
        self._checkpoint(job)
        return False

    def _transcribe(self, job, media):
        settings = job['arguments']['settings']
        progress = self._job_progress(job)
        if self._factory is not None:
            engine = self._factory(**_engine_settings(settings))
            result = _run_engine(engine, settings, media,
                                 lambda: self._cancelled(job), progress.emit)
            if not result:
                raise MCPError('CANCELLED', 'Transcription cancelled.')
            if Path(result) != media.with_suffix('.srt'):
                raise MCPError('INVALID_SUBTITLE', 'Unexpected transcription output.')
            return _execution_report(engine, settings)
        context = multiprocessing.get_context('spawn')
        read, write = context.Pipe(duplex=False)
        cancel = context.Event()
        process = context.Process(target=_inference_child, args=(settings, str(media), write, cancel, str(self.state.path)))
        process.start()
        write.close()
        message, failure = None, None
        try:
            while process.is_alive():
                try:
                    self._checkpoint(job)
                except MCPError as error:
                    failure = error
                    cancel.set()
                if message is None and failure is None:
                    try:
                        if not read.poll(.05):
                            process.join(.05)
                            continue
                        event = json.loads(read.recv_bytes(4096).decode())
                        if isinstance(event, dict) and event.get('event') == 'progress':
                            value = {k: v for k, v in event.items() if k != 'event'}
                            if not valid_progress(value):
                                raise ValueError('Invalid progress')
                            progress.emit(value)
                        else:
                            message = event
                    except (ValueError, OSError, EOFError):
                        failure = MCPError('TRANSCRIPTION_FAILED', 'Invalid worker response.')
                        cancel.set()
                process.join(.05)
            process.join()  # MUST exit before releasing the shared inference lock.
            # The final response ends this protocol. On Windows, polling a
            # drained named pipe after its writer exits can raise WinError 109.
            # Never discard a received result by probing the closed pipe again.
            while message is None and failure is None:
                try:
                    if not read.poll():
                        break
                    event = json.loads(read.recv_bytes(4096).decode())
                except EOFError:
                    break
                except (ValueError, OSError) as error:
                    raise MCPError('TRANSCRIPTION_FAILED', 'Worker connection ended without a valid result.') from error
                if isinstance(event, dict) and event.get('event') == 'progress':
                    value = {k: v for k, v in event.items() if k != 'event'}
                    if not valid_progress(value):
                        raise MCPError('TRANSCRIPTION_FAILED', 'Invalid worker progress.')
                    progress.emit(value)
                else:
                    message = event
            if failure:
                raise failure
            if not isinstance(message, dict) or not message.get('ok'):
                if isinstance(message, dict) and message.get('diagnostic'):
                    diagnostic = message['diagnostic']
                    self._update_job(job['id'], worker_diagnostic=diagnostic)
                raise MCPError((message or {}).get('error', 'TRANSCRIPTION_FAILED'), 'Transcription did not complete.')
            return {'transcription': message['transcription'], 'batch_decision': message.get('batch_decision'),
                    'output_language': output_language(message.get('output_language')), 'review': message.get('review')}
        finally:
            if process.is_alive():
                cancel.set()
                process.join()
            read.close()
            process.close()

    def _export_summary(self, job, tracks, inventory):
        transcriptions = []
        cue_counts = dict(inventory)
        reviews = {language: review_summary(None) for language in inventory}
        for track in tracks:
            source = self.state.get('sources', track['source_id'])
            self._source_authorized(source, job['generation'])
            info = source.get('transcription')
            if info is not None and info not in transcriptions:
                transcriptions.append(info)
            reviews[track['language']] = review_summary(track_review(track, source))
        return dict(languages=list(inventory), cue_counts=cue_counts, review_by_language=reviews,
                    unchecked_languages=[lang for lang, review in reviews.items()
                                         if review.get('review_count') is None],
                    transcriptions=transcriptions)

    def _export_scorm(self, job, asset, media, subtitles, tracks, version, progress):
        from mcp_projects import scorm_course
        from scorm_export import write_course

        args = job['arguments']
        course = scorm_course(self.state, asset, job, media, subtitles, lambda: self._cancelled(job))
        source = Path(asset['relative'])
        relative = '' if source.parent == Path('.') else source.parent.as_posix()
        title = args['title'] or (course.title if course.chapters is not None else source.stem)
        threshold = args['completion_threshold']
        report_score = args.get('report_score', False)

        @contextlib.contextmanager
        def authorize(inventory):
            self._update_job(job['id'], state='validating', stage='package')
            self._tracks(job['asset_id'], args['track_ids'], job['generation'])
            if self._asset_hash(asset, job['generation']) != version:
                raise MCPError('SOURCE_CHANGED', 'Media changed during export publication.')
            self._update_job(job['id'], state='publishing', stage='package')
            with self._job_commit(job) as current:
                project_for_asset(self.state, asset, job['generation'])
                result = self._export_summary(job, tracks, inventory)
                yield
                current.update(state='succeeded', stage='complete', result=dict(
                    result, player_type=args['player_type'], output_format='scorm12',
                    completion_threshold=threshold, report_score=report_score,
                    zip_path=str(Path(parent.path) / name),
                    source_path=str(Path(parent.path) / source.name)))

        with self.state.directory(asset['root_id'], relative, admitted_generation=job['generation']) as parent:
            for i in range(1, 10001):
                name = source.stem + '-scorm' + (f'-{i}' if i > 1 else '') + '.zip'
                if parent.info(name) is not None:
                    continue
                try:
                    write_course(course, parent, name, title=title, threshold=threshold, report_score=report_score,
                                 progress=lambda done, size: progress.progress(done / size if size else 1.),
                                 default_subtitle=args['default_subtitle'], publication=authorize,
                                 cancelled=lambda: self._cancelled(job))
                    return
                except FileExistsError:
                    continue
                except ValueError as error:
                    raise MCPError('INVALID_PROJECT', 'Check the MP4, course title and subtitle tracks.') from error
            raise MCPError('OUTPUT_EXISTS', 'No fresh ZIP name is available.')

    def _export(self, job, asset, media, workspace, version):
        arguments = job['arguments']
        progress = self._job_progress(job)
        progress.stage('export')
        tracks = self._tracks(job['asset_id'], arguments['track_ids'], job['generation'])
        subtitles = []
        for track in tracks:
            name = 'media.' + track['language'] + '.srt'
            workspace.write_bytes(name, track['text'].encode('utf-8'), exclusive=True)
            subtitles.append(SubtitleSource(Path(workspace.path) / name, track['language']))
        if arguments.get('output_format') == 'scorm12':
            return self._export_scorm(job, asset, media, tuple(subtitles), tracks, version, progress)
        request = ExportRequest(media, tuple(subtitles),
                                Metadata(arguments['title'] or Path(asset['relative']).stem),
                                Path(workspace.path), 'package', arguments['default_subtitle'])
        player_type = arguments.get('player_type', 'mp4')
        if player_type in ('opencam', 'evercam'):
            from types import SimpleNamespace
            built = SimpleNamespace(folder=build_project(self.state, asset, job, media, workspace,
                tuple(subtitles), lambda: self._cancelled(job)))
        else:
            built = export_package(request, app_version='mcp-1', progress=lambda done, total: progress.progress(done / total if total else 1.),
                                   cancelled=lambda: self._cancelled(job))
        inventory = player_inventory(built.folder, player_type)
        self._checkpoint(job)
        if self._asset_hash(asset, job['generation']) != version:
            raise MCPError('SOURCE_CHANGED', 'Media changed during export.')
        self._update_job(job['id'], state='validating', stage='package')
        relative_parent = Path(asset['relative']).parent
        relative = '' if relative_parent == Path('.') else relative_parent.as_posix()
        # Export core reopens its output path. Build privately, then publish
        # through the pinned authorized parent so replaced ancestors cannot
        # redirect the final package outside policy roots.
        with self.state.directory(asset['root_id'], relative, admitted_generation=job['generation']) as parent:
            with StagedDirectory(parent) as output, SafeDirectory(built.folder) as package:
                for path in sorted(built.folder.rglob('*')):
                    if path.is_dir():
                        continue
                    name = path.relative_to(built.folder).as_posix()
                    if name == 'media.mp4':
                        with package.open_read(name) as source:
                            progress.stage('package')
                            size = os.fstat(source.fileno()).st_size
                            output.copy_from(source, name, progress=lambda n: progress.progress(n / size if size else 1.),
                                             cancelled=lambda: self._cancelled(job))
                    else:
                        with contextlib.ExitStack() as stack:
                            current = package
                            for part in Path(name).parts[:-1]:
                                current = stack.enter_context(current.child(part))
                            resource_limit = (32 if player_type in ('opencam', 'evercam') else 8) * 1024 * 1024
                            with current.open_read(Path(name).name) as source:
                                raw = source.read(resource_limit + 1)
                            if len(raw) > resource_limit:
                                raise MCPError('STORAGE_LIMIT', 'Package resource exceeds its size limit.')
                            output.write_bytes(name, raw)
                self._tracks(job['asset_id'], arguments['track_ids'], job['generation'])
                self._checkpoint(job)
                if self._asset_hash(asset, job['generation']) != version:
                    raise MCPError('SOURCE_CHANGED', 'Media changed during export publication.')
                self._update_job(job['id'], state='publishing', stage='package')
                base = Path(asset['relative']).stem + '-web'
                validate_folder_name(base)
                with self._job_commit(job) as current:
                    project_for_asset(self.state, asset, job['generation'])
                    summary = self._export_summary(job, tracks, inventory)
                    # Attest the pinned package before its exclusive rename.
                    # On Windows the publisher retains DELETE access; reopening
                    # without delete sharing would conflict with our own lease.
                    # The rename preserves these object identities, and later
                    # local opening still revalidates them under current policy.
                    with output.directory.open_read('index.html') as index:
                        validation = {'directory': directory_identity(output.directory),
                                      'index': file_version(index)}
                    for collision in range(1, 10001):
                        name = base if collision == 1 else base + '-' + str(collision)
                        try:
                            folder = output.publish(name)
                            break
                        except FileExistsError:
                            continue
                    else:
                        raise MCPError('OUTPUT_EXISTS', 'No fresh export name is available.')
                    current.update(state='succeeded', stage='complete', result={
                        'folder': str(folder), 'index_path': str(folder / 'index.html'),
                        'player_type': player_type,
                        **summary,
                        'source_path': str(Path(parent.path) / Path(asset['relative']).name)})
                    current['result_validation'] = validation
