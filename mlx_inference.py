"""Per-call MLX Whisper adapter. No global patches or extra model copies."""
import os
import math
import time
from types import FunctionType, SimpleNamespace

from batch_quality import BatchQualityError
from safe_files import ExportCancelled

RATE = 16000


def progress_detail(fraction, duration, elapsed, work_fraction=None):
    def clock(value):
        seconds = round(value)
        return f'{seconds // 60:02d}:{seconds % 60:02d}'
    text = f'MLX 已處理 {clock(duration * fraction)} / {clock(duration)}'
    work = fraction if work_fraction is None else work_fraction
    if 0 < work < 1 and elapsed > 0:
        text += ' · 預估剩餘 ' + clock(elapsed * (1 - work) / work)
    return text


def speech_ranges(audio, spans=None):
    if spans is None:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        spans = get_speech_timestamps(audio, VadOptions(
            max_speech_duration_s=28, min_silence_duration_ms=500, speech_pad_ms=200))
    ranges = []
    for span in spans:
        start, end = int(span['start']), int(span['end'])
        if not (0 <= start < end <= len(audio) and end - start <= 30 * RATE
                and (not ranges or start >= ranges[-1][1])):
            raise BatchQualityError('語音分段的時間範圍異常。')
        if ranges and end - ranges[-1][0] <= 30 * RATE:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return ranges


def prefer_native(samples, ranges):
    """Only split automatically when VAD removes substantial decoder work."""
    kept = sum(end - start for start, end in ranges)
    return (len(ranges) < 2 or len(ranges) >= math.ceil(samples / (30 * RATE))
            or kept >= .75 * samples)


def supports_batch(native):
    api = getattr(native, '__globals__', {})
    if not callable(getattr(api.get('ModelHolder'), 'get_model', None)):
        return False
    return isinstance(native, FunctionType) and all(name in api for name in (
        'ModelHolder', 'mx', 'log_mel_spectrogram', 'N_SAMPLES', 'N_FRAMES', 'pad_or_trim'))


def prepare_model(native, path):
    api = native.__globals__
    return api['ModelHolder'].get_model(path, api['mx'].float16)


def _scoped(native, **overrides):
    # mlx-whisper exposes neither progress nor predecoded windows in transcribe.
    # Bind dependencies in a private namespace so another job cannot see them.
    fn = FunctionType(native.__code__, dict(native.__globals__, **overrides),
                      native.__name__, native.__defaults__, native.__closure__)
    fn.__kwdefaults__ = native.__kwdefaults__
    return fn


class _ObservedMel:
    """Observe the real native seek, including skipped silent windows.

    mlx-whisper's tqdm counter skips updates on no-speech windows. The start
    of the next frame slice includes those windows and any partial seeks.
    Always return the underlying MLX array to the actual model.
    """
    def __init__(self, mel, padding, report, check):
        self.mel, self.report, self.check = mel, report, check
        self.total = len(mel) - padding
        self.last = 0

    def __getattr__(self, name):
        return getattr(self.mel, name)

    def __getitem__(self, key):
        self.check()
        if isinstance(key, slice) and key.start and self.last < key.start < self.total:
            self.last = key.start
            self.report(self.last / self.total)
            self.check()
        return self.mel[key]


class _AlignedModel:
    """Keep only the most recent decode's features, scoped to this request."""
    def __init__(self, model, mx, check):
        self.model, self.mx, self.check = model, mx, check
        self.window = self.features = None

    def __getattr__(self, name):
        return getattr(self.model, name)

    def decode(self, segment, options):
        self.check()
        self.window = self.features = None
        result = self.model.decode(segment, options)
        self.window = segment
        self.features = getattr(result, 'audio_features', None)
        return result

    def forward_with_cross_qk(self, mel, tokens):
        self.check()
        window, features = self.window, self.features
        self.window = self.features = None
        if features is not None and window is not None:
            try:
                if (mel.shape == (1, *window.shape) and mel.dtype == window.dtype
                        and self.mx.array_equal(mel[0], window)):
                    logits, _, cross_qk = self.model.decoder(tokens, features[None])
                    return logits, cross_qk
            except (AttributeError, TypeError, ValueError, NotImplementedError):
                # An incompatible decoder must still get native word alignment.
                pass
        return self.model.forward_with_cross_qk(mel, tokens)


class _BatchModel(_AlignedModel):
    """Serve only the first decode of each clip from one batched forward pass.

    Native transcribe still owns prompt tokenization, timestamp/word alignment,
    temperature retries and any trailing partial windows. Never replay a result
    on a retry or reuse one clip's tokens for another clip.
    """
    def __init__(self, model, api, mels, check):
        super().__init__(model, api['mx'], check)
        self.api, self.mels = api, mels
        self.results = None
        self.index = 0
        self.first = True

    def decode(self, segment, options):
        self.check()
        if not self.first:
            return super().decode(segment, options)
        self.first = False
        if self.results is None:
            mx = self.api['mx']
            frames = self.api['N_FRAMES']
            # Native pads the waveform by 30s, then trims mel to actual content
            # and zero-pads to the decoder window. Mirror it for later clips.
            windows = [segment] + [
                self.api['pad_or_trim'](mel[:len(mel)-frames], frames, axis=-2).astype(mx.float16)
                for mel in self.mels[1:]]
            self.results = self.model.decode(mx.stack(windows), options)
            self.check()
            if len(self.results) != len(windows):
                raise BatchQualityError('批次解碼片段數量不符。')
        result = self.results[self.index]
        self.window = segment
        self.features = getattr(result, 'audio_features', None)
        return result


def _decode_group(native, audio, group, options, check, report):
    api = native.__globals__
    mx = api['mx']
    model = prepare_model(native, options['path_or_hf_repo'])
    mels = [api['log_mel_spectrogram'](mx.array(audio[start:end]),
            n_mels=model.dims.n_mels, padding=api['N_SAMPLES']) for start, end in group]
    proxy = _BatchModel(model, api, mels, check)
    run = _scoped(native, ModelHolder=SimpleNamespace(get_model=lambda *a, **kw: proxy),
                  log_mel_spectrogram=lambda *a, **kw: mels[proxy.index])
    for index, (start, end) in enumerate(group):
        check()
        proxy.index, proxy.first, proxy.features = index, True, None
        result = run(audio[start:end], **options)
        options['language'] = result['language']
        if proxy.first or not any(row['text'].strip() for row in result['segments']):
            raise BatchQualityError('語音片段未取得有效字幕。')
        offset = start / RATE
        for row in result['segments']:
            if row['start'] < 0 or row['end'] > (end - start) / RATE + .5:
                raise BatchQualityError('字幕超出語音片段。')
            yield dict(row, start=row['start'] + offset, end=row['end'] + offset,
                       words=[dict(word, start=word['start'] + offset, end=word['end'] + offset)
                              for word in row.get('words', [])])
        check()
        report(end)


def transcribe(native, audio, options, *, batch_size=None, progress=None,
               cancelled=None, stage=None, ranges=None):
    started = time.monotonic()
    duration = 0 if isinstance(audio, (str, bytes, os.PathLike)) else len(audio) / RATE

    def check():
        if cancelled and cancelled():
            raise ExportCancelled('已取消 MLX 辨識。')

    def report(fraction, work_fraction=None):
        if stage and duration:
            stage('recognition', progress_detail(fraction, duration, time.monotonic() - started, work_fraction))
        if progress:
            progress(fraction)

    check()
    if not batch_size:
        if supports_batch(native):
            api = native.__globals__
            def observe(*args, **kwargs):
                mel = api['log_mel_spectrogram'](*args, **kwargs)
                return _ObservedMel(mel, api['N_FRAMES'], report, check)
            def load(*args, **kwargs):
                model = api['ModelHolder'].get_model(*args, **kwargs)
                return _AlignedModel(model, api['mx'], check) if options.get('word_timestamps') else model
            native = _scoped(native, log_mel_spectrogram=observe,
                             ModelHolder=SimpleNamespace(get_model=load))
        result = native(audio, **options)
        check()
        report(1.)
        check()
        return result

    if ranges is None:
        ranges = speech_ranges(audio)
    check()
    if len(ranges) < 2:
        raise BatchQualityError('可合併辨識的語音不足兩段。')
    segments = []
    local = dict(options)
    # The progress position uses original audio time. Long silent gaps take
    # no decoder time, so estimate remaining work from speech windows only.
    completed_count = 0

    def completed(end):
        nonlocal completed_count
        completed_count += 1
        report(1. if end == ranges[-1][1] else end / len(audio), completed_count / len(ranges))

    for index in range(0, len(ranges), batch_size):
        check()
        group = ranges[index:index+batch_size]
        segments.extend(_decode_group(native, audio, group, local, check, completed))
    check()
    return dict(language=local['language'], segments=segments)
