import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import numpy as np

from batch_policy import choose_batch, decision_summary, ResourceSnapshot, GiB
from batch_quality import BatchQualityError
from mlx_inference import speech_ranges, transcribe, progress_detail

# Minimal stand-in for the native Python entry point. No MLX needed on CI.
def native(audio, *, path_or_hf_repo, language=None, **kwargs):
    model = ModelHolder.get_model(path_or_hf_repo, mx.float16)
    mel = log_mel_spectrogram(audio, n_mels=80, padding=N_SAMPLES)
    rows = []
    for index in range(0, len(audio), N_SAMPLES):
        opts = SimpleNamespace(language=language or 'zh', task=kwargs['task'])
        value = model.decode(mel[index:index+N_SAMPLES], opts)
        if value == 'retry':
            value = model.decode(mel[index:index+N_SAMPLES], opts)
        rows.append(dict(start=0., end=1., text=value, words=[dict(start=.2, end=.9, word=value)]))
    return dict(segments=rows, language=opts.language)


class MLXTests(unittest.TestCase):
    def test_native_alignment_reuses_matching_window_only(self):
        import mlx_inference
        # The encoder writes a unique value into each feature vector.
        class Tiny:
            encodes = 0
            def encode(self, mel):
                self.encodes += 1
                return mel * 3
            def decode(self, mel, opts):
                return SimpleNamespace(audio_features=self.encode(mel))
            def decoder(self, tokens, features):
                return features[0,0].item(), None, 'qk'
            def forward_with_cross_qk(self, mel, tokens):
                return self.encode(mel)[0,0].item(), 'qk'
        raw = Tiny()
        adapter = mlx_inference._AlignedModel(raw, np, lambda:None)
        adapter.decode(np.array([2]), None)
        self.assertEqual(adapter.forward_with_cross_qk(np.array([[2]]), None), (6, 'qk'))
        self.assertEqual(raw.encodes, 1)
        adapter.decode(np.array([7]), None)
        self.assertEqual(adapter.forward_with_cross_qk(np.array([[9]]), None), (27, 'qk'))
        self.assertEqual(raw.encodes, 3)
        adapter.decode(np.array([3], dtype=np.float16), None)
        adapter.forward_with_cross_qk(np.array([[3]], dtype=np.float32), None)
        self.assertEqual(raw.encodes, 5)
        adapter.forward_with_cross_qk(np.array([[3]], dtype=np.float16), None)
        self.assertEqual(raw.encodes, 6)

    def test_auto_prefers_continuous_speech_and_short_lessons_in_native_mode(self):
        import mlx_inference
        choose = mlx_inference.prefer_native
        self.assertTrue(choose(960000, [(0,460000),(470000,940000)]))
        self.assertTrue(choose(480000, [(0,110000),(350000,465000)]))
        self.assertTrue(choose(2000000, []))
        self.assertFalse(choose(2000000, [(0,160000),(950000,1150000)]))

    def setUp(self):
        self.progress = []
        self.model = Mock()
        self.model.dims.n_mels = 80
        self.model.decode.side_effect = lambda mel, opts: ['retry','B'] if mel.ndim == 2 else 'A'
        self.audio = np.zeros(16000*60, dtype=np.float32)
        self.options = dict(path_or_hf_repo='/cached', task='transcribe', word_timestamps=True)
        self.api = dict(mx=SimpleNamespace(array=np.asarray, stack=np.stack, float16=np.float16),
                        ModelHolder=SimpleNamespace(get_model=lambda *args:self.model),
                        log_mel_spectrogram=lambda a, **kwargs:np.pad(a, (0, 480000)), N_SAMPLES=480000, N_FRAMES=480000,
                        pad_or_trim=lambda a,n,**kwargs:np.pad(a, (0,n-len(a))))
        from types import FunctionType
        self.native = FunctionType(native.__code__, dict(globals(), **self.api))
        self.native.__kwdefaults__ = native.__kwdefaults__

    def run_audio(self, **kwargs):
        return transcribe(self.native, self.audio, self.options, progress=self.progress.append, **kwargs)

    def test_progress_is_measured_and_isolated(self):
        self.run_audio()
        self.assertEqual(self.progress, [.5, 1.])
        self.assertIs(self.native.__globals__['log_mel_spectrogram'], self.api['log_mel_spectrogram'])
        self.assertIn('00:30 / 01:00', progress_detail(.5, 60, 8))
        self.assertIn('00:08', progress_detail(.5, 60, 8))

    def test_cancel_before_next_window(self):
        from safe_files import ExportCancelled
        with self.assertRaises(ExportCancelled):
            self.run_audio(cancelled=lambda:bool(self.progress))
        self.assertEqual(self.model.decode.call_count, 1)

    def test_vad_batch_uses_native_retry_and_restores_time(self):
        with patch('mlx_inference.speech_ranges', return_value=[(16000, 400000), (512000, 950000)]):
            result = self.run_audio(batch_size=2)
        self.assertEqual(self.model.decode.call_count, 2)
        self.assertEqual(self.model.decode.call_args_list[0].args[0].shape[0], 2)
        a,b = result['segments']
        self.assertEqual((a['text'], b['text']), ('A','B'))
        self.assertEqual((a['start'], b['words'][0]['start']), (1.,32.2))
        self.assertEqual(self.progress, sorted(self.progress))
        self.assertEqual(self.progress[-1], 1.)

    def test_oom_and_quality_fallback_publish_once(self):
        from pathlib import Path
        import sys
        import tempfile
        import transcriber

        for error, reason in [(MemoryError(), 'oom'), (ValueError('incompatible'), 'quality')]:
            engine = transcriber.SubtitleTranscriber('medium', 'mlx')
            engine.model_type = 'mlx-whisper'
            engine.mlx_model_path = '/cached'
            def decode(mel, opts):
                if mel.ndim == 2:
                    raise error
                return 'native'
            self.model.decode.side_effect = decode
            events = []
            # A localized error must not turn into a console encoding error.
            with tempfile.TemporaryDirectory() as folder, \
                    io.TextIOWrapper(io.BytesIO(), encoding='cp1252') as console, \
                    patch.object(sys, 'stdout', console), \
                    patch.dict(sys.modules, {'mlx_whisper': SimpleNamespace(transcribe=self.native),
                        'faster_whisper.audio': SimpleNamespace(decode_audio=lambda *args:self.audio)}), \
                    patch('inference_optimizations.as_mlx_audio', side_effect=lambda a:a), \
                    patch('batch_policy.probe_resources', return_value=ResourceSnapshot(8*GiB,16*GiB,8)), \
                    patch('mlx_inference.speech_ranges', return_value=[(0,400000),(500000,900000)]):
                output = engine.run(str(Path(folder)/'demo.wav'), batch_acceleration=True,
                                    batch_size=2, progress_callback=events.append)
                self.assertIn('native', Path(output).read_text(encoding='utf-8'))
                self.assertEqual(list(Path(folder).iterdir()), [Path(output)])
                self.assertEqual(engine.last_batch_decision['reason'], reason)
                self.assertIsNone(engine.last_batch_decision['effective_size'])
                self.assertEqual(events.count(1.), 1)

    def test_batch_cancel_and_short_audio(self):
        from safe_files import ExportCancelled
        with patch('mlx_inference.speech_ranges', return_value=[(0,400000),(500000,900000)]):
            with self.assertRaises(ExportCancelled):
                self.run_audio(batch_size=2, cancelled=lambda:bool(self.progress))
        with patch('mlx_inference.speech_ranges', return_value=[]):
            with self.assertRaises(BatchQualityError):
                self.run_audio(batch_size=2)

    def test_ranges_keep_original_time_and_reject_overlap(self):
        spans = [dict(start=0,end=16000),dict(start=32000,end=64000),dict(start=480000,end=512000)]
        self.assertEqual(speech_ranges(self.audio, spans), [(0,64000),(480000,512000)])
        with self.assertRaises(BatchQualityError):
            speech_ranges(self.audio, spans[::-1])

    def test_unsupported_model_holder_uses_unmodified_native_api(self):
        from mlx_inference import supports_batch
        from types import FunctionType
        changed = FunctionType(native.__code__, dict(self.native.__globals__, ModelHolder=object()))
        self.assertFalse(supports_batch(changed))

    def test_single_window_auto_skips_vad_and_does_not_report_invented_confidence(self):
        import sys, tempfile, transcriber
        from pathlib import Path
        engine = transcriber.SubtitleTranscriber('medium','mlx')
        engine.model_type = 'mlx-whisper'
        engine.mlx_model_path = '/cached'
        logs=[]
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(sys.modules, {'mlx_whisper':SimpleNamespace(transcribe=self.native),
                    'faster_whisper.audio': SimpleNamespace(decode_audio=lambda *args:self.audio[:160000])}), \
                patch('inference_optimizations.as_mlx_audio',side_effect=lambda a:a), \
                patch('batch_policy.probe_resources',return_value=ResourceSnapshot(8*GiB,16*GiB,8)), \
                patch('mlx_inference.speech_ranges',return_value=[]) as vad:
            out=engine.run(str(Path(folder)/'short.wav'),batch_acceleration=True,batch_size='auto',
                           log_callback=logs.append)
            self.assertTrue(Path(out).is_file())
            vad.assert_not_called()
            self.assertFalse(any('信心度: 1.00' in msg for msg in logs))
            self.assertEqual(engine.last_batch_decision['reason'],'native')
    def test_unified_memory_policy(self):
        for device in ('mlx','mps'):
            self.assertIsNone(choose_batch('medium', device,'int8',ResourceSnapshot(GiB,8*GiB,8)).size)
            decision = choose_batch('medium', device,'int8', ResourceSnapshot(7*GiB,16*GiB,8))
            self.assertEqual(decision.size, 2)
            self.assertIsNotNone(decision_summary(dict(requested_mode='auto',effective_size=2,
                reason='automatic',rationale=decision.reason)))
