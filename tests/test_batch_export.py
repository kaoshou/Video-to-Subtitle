from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile
import json

from scripts.smoke_web_export import run_smoke
import scorm_export


class BatchExportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        run_smoke(self.root)
        self.video = self.root / 'demo.mp4'

    def test_folder_discovery_skips_outputs_links_and_duplicates(self):
        course = self.root / '課程.ecmx.mp4'
        course.mkdir()
        (course/'media.mp4').write_bytes(self.video.read_bytes())
        (course/'config.js').write_text('var config={title:"第一堂",index:[{title:"簡介",time:0}]};', encoding='utf8')
        try:
            (self.root/'alias.mp4').symlink_to(self.video)
        except OSError:
            pass
        files = scorm_export.batch_sources([self.root, self.video, course])
        self.assertCountEqual(files, [self.video,course/'media.mp4'])
        results = scorm_export.export_batch(files, ('html','scorm12'), threshold=95, report_score=True)
        self.assertEqual(len(results),4)
        self.assertTrue(all(not row.error for row in results),results)
        for row in results:
            if row.path.suffix == '.zip':
                with ZipFile(row.path) as archive:
                    data = archive.read('player-config.js').decode()
                self.assertIs(json.loads(data.split('=',1)[1].strip().rstrip(';'))['scormReportScore'], True)
            else:
                self.assertNotIn('scormReportScore', (row.path/'player-config.js').read_text(encoding='utf8'))
        self.assertTrue((self.root/'demo-web-2'/'index.html').exists())
        with ZipFile(self.root/'demo-scorm.zip') as z:
            self.assertIn(b'"scormThreshold": 95', z.read('player-config.js'))
            self.assertIn(b'zh-TW',z.read('subtitles-data.js'))
        html, = course.glob('*-web')
        config = (html/'player-config.js').read_text(encoding='utf-8')
        self.assertEqual(json.loads(config.split('=',1)[1].strip().rstrip(';'))['index'][0]['title'],'簡介')
        self.assertNotIn('scorm12', (html/'index.html').read_text(encoding='utf-8'))
        self.assertCountEqual(scorm_export.batch_sources([self.root]),files)

    def test_same_names_and_bad_file_do_not_block_later_jobs(self):
        other = self.root/'other'
        other.mkdir()
        second = other/'demo.mp4'
        second.write_bytes(self.video.read_bytes())
        broken = self.root/'broken.mp4'
        broken.write_bytes(b'broken')
        results = scorm_export.export_batch([self.video,broken,second], ('scorm12',), destination=other)
        self.assertTrue(results[1].error)
        self.assertFalse((other/'broken-scorm.zip').exists())
        self.assertEqual(results[0].path, other/'demo-scorm.zip')
        with ZipFile(results[0].path) as archive:
            self.assertIn(b'"scormThreshold": null', archive.read('player-config.js'))
        self.assertEqual(results[2].path, other/'demo-scorm-2.zip')
        self.assertEqual(results[0].track_count, 2)
        self.assertEqual(results[2].track_count, 0)
        self.assertEqual(self.video.read_bytes(), second.read_bytes())

    def test_cancel_keeps_finished_items_only(self):
        stop = []
        result = scorm_export.export_batch([self.video], ('html','scorm12'),
            cancelled=lambda: bool(stop), on_result=stop.append)
        self.assertEqual(len(result),1)
        self.assertTrue((result[0].path/'index.html').exists())
        self.assertFalse(list(self.root.glob('*.zip')))
        self.assertFalse(list(self.root.glob('.vts-*')))
