import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree
from zipfile import ZipFile

from safe_files import ExportCancelled
from scripts.smoke_web_export import run_smoke
from scorm_export import course_from, export_scorm


class ScormTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.html = run_smoke(self.root)
        self.video = self.root / 'demo.mp4'
        self.target = self.root / '課程.zip'

    def test_mp4_package_manifest_tracks_and_original_html(self):
        source = course_from(self.video)
        self.assertEqual(len(source.tracks), 2)
        export_scorm(source, self.target, title='程式 <入門> & 進階', threshold=85)
        with ZipFile(self.target) as z:
            self.assertIsNone(z.testzip())
            doc = ElementTree.fromstring(z.read('imsmanifest.xml'))
            ns = {'m': 'http://www.imsproject.org/xsd/imscp_rootv1p1p2'}
            res, = doc.findall('.//m:resource', ns)
            self.assertEqual(res.get('{http://www.adlnet.org/xsd/adlcp_rootv1p2}scormtype'), 'sco')
            self.assertEqual(res.get('href'), 'index.html')
            item = doc.find('.//m:item', ns)
            self.assertEqual(item.get('identifierref'), res.get('identifier'))
            self.assertEqual(item.findtext('m:title', namespaces=ns), '程式 <入門> & 進階')
            self.assertEqual({f.get('href') for f in res}, set(z.namelist()) - {'imsmanifest.xml'})
            self.assertEqual(z.read('media.mp4'), self.video.read_bytes())
            self.assertIn(b'js/scorm12.js', z.read('index.html'))
            self.assertIn(b'css/scorm12.css', z.read('index.html'))
            self.assertIn('css/scorm12.css', z.namelist())
            self.assertIn(b'LMSInitialize', z.read('js/scorm12.js'))
            tracks = self.payload(z, 'subtitles-data.js')['tracks']
            self.assertEqual({t['language'] for t in tracks}, {'zh-TW', 'en'})
            config = self.payload(z, 'player-config.js')
            self.assertEqual(config['scormThreshold'], 85)
            self.assertFalse(config.get('scormReportScore', False))
            self.assertEqual(config['mode'], 'standalone')
            self.assertNotIn(str(self.root), str(config))
        self.assertNotIn('scorm', self.html.index_path.read_text(encoding='utf8').lower())
        with self.assertRaises(FileExistsError):
            export_scorm(source, self.target)

    def payload(self, z, name):
        return json.loads(z.read(name).decode().split('=', 1)[1].strip().removesuffix(';'))

    def test_evercam_preserves_chapters_but_never_embeds_source_scripts(self):
        folder = self.html.folder
        (folder / 'config.js').write_text('var config = {title:"課程",index:[{title:"前言",time:0},'
            '{title:"實作",time:2500,indent:1}],src:[{src:"https://private.invalid"}],};', encoding='utf8')
        (folder / 'index.html').write_text('PRIVATE', encoding='utf8')
        course = course_from(folder)
        export_scorm(course, self.target)
        with ZipFile(self.target) as z:
            config = self.payload(z, 'player-config.js')
            self.assertEqual(config['title'], '課程')
            self.assertEqual(config['index'][1]['time'], 2500)
            self.assertEqual(config['mode'], 'evercam')
            self.assertNotIn('private.invalid', str(config))
            self.assertNotIn('config.js', z.namelist())
            self.assertNotIn(b'PRIVATE', z.read('index.html'))
        self.assertEqual((folder / 'index.html').read_text(), 'PRIVATE')
        (folder / 'config.js').write_text('var config = {index:load()};', encoding='utf8')
        with self.assertRaises(ValueError):
            course_from(folder)

    def test_cancellation_and_invalid_options_publish_nothing(self):
        course = course_from(self.video)
        with self.assertRaises(ValueError):
            export_scorm(course, self.target, threshold=0)
        progress = []
        with self.assertRaises(ExportCancelled):
            export_scorm(course, self.target, progress=lambda n,t: progress.append(n),
                         cancelled=lambda: bool(progress))
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.root.glob('.vts-*')))

    def test_evercam_static_comments_and_missing_chapter_list(self):
        folder = self.html.folder
        (folder / 'config.js').write_text(
            "// static data\nwindow.config = {title:'第一講',index:[{title:'前言',time:0}, /*end*/ ],};",
            encoding='utf8')
        course = course_from(folder)
        self.assertEqual(course.chapters[0]['title'], '前言')
        (folder / 'config.js').write_text('var config={title:"無章節"};', encoding='utf8')
        export_scorm(course_from(folder),self.target)
        with ZipFile(self.target) as archive:
            self.assertEqual(self.payload(archive,'player-config.js')['mode'],'standalone')

    def test_export_refuses_insufficient_storage(self):
        from unittest.mock import patch
        course = course_from(self.video)
        with patch('shutil.disk_usage') as usage:
            usage.return_value.free = 1
            with self.assertRaisesRegex(OSError, '空間'):
                export_scorm(course, self.target)
            self.assertFalse(self.target.exists())

    def test_replacing_video_after_selection_cannot_mix_it_with_stale_subtitles(self):
        course = course_from(self.video)
        replacement = self.root / 'other.mp4'
        replacement.write_bytes(self.video.read_bytes())
        replacement.replace(self.video)
        with self.assertRaisesRegex(ValueError, '重新選'):
            export_scorm(course, self.target)
        self.assertFalse(self.target.exists())

    def test_input_swapped_for_link_is_rejected(self):
        course = course_from(self.video)
        self.video.rename(self.root / 'private.mp4')
        try:
            self.video.symlink_to(self.root / 'private.mp4')
        except OSError:
            self.skipTest('symlinks unavailable')
        with self.assertRaises(OSError):
            export_scorm(course, self.target)
        self.assertFalse(self.target.exists())
