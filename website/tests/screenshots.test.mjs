import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

// Keep labels tied to verified capture metadata; never relabel old pixels.
test('published screenshots identify their actual capture version and platform', async () => {
  const root = new URL('../../', import.meta.url);
  const capture = JSON.parse(await readFile(new URL('docs/screenshots.json', root), 'utf8'));
  const version = capture.version;
  const project = await readFile(new URL('pyproject.toml', root), 'utf8');
  const current=project.match(/^version = "(\d+\.\d+\.\d+)"/m)?.[1];
  const [major,minor,patch]=version.split('.').map(Number);
  const [currentMajor,currentMinor,currentPatch]=current.split('.').map(Number);
  assert.ok(major<currentMajor || (major===currentMajor &&
    (minor<currentMinor || (minor===currentMinor && patch<=currentPatch))),
    'Captures may retain their genuine older version, but never claim an unreleased future version');
  const readme = await readFile(new URL('README.md', root), 'utf8');
  const { renderHome } = await import('../src/content.mjs');
  assert.ok(readme.includes(`截圖均擷取自 **v${version}**`));
  assert.ok(renderHome().includes(`桌面程式畫面為 v${version} 在 Linux`));
  for (const name of ['screenshot_main.png', 'screenshot_editor.png', 'screenshot_models.png', 'screenshot_advanced.png', 'screenshot_batch.png', 'screenshot_scorm.png', 'screenshot_mcp_connect.png', 'screenshot_mcp_jobs.png', 'screenshot_mcp_advanced.png']) {
    const png = await readFile(new URL(name, root));
    const metadata = {};
    for (let offset = 8; offset + 12 <= png.length;) {
      const length = png.readUInt32BE(offset);
      const type = png.toString('ascii', offset + 4, offset + 8);
      const data = png.subarray(offset + 8, offset + 8 + length);
      if (type === 'tEXt') {
        const separator = data.indexOf(0);
        metadata[data.subarray(0, separator).toString('latin1')] = data.subarray(separator + 1).toString('latin1');
      }
      offset += length + 12;
    }
    assert.equal(metadata.Software, `Video to Subtitle ${version}`, `${name}: mislabeled or unverified capture`);
    assert.match(metadata.SourceCommit ?? '', /^[0-9a-f]{40}$/);
    assert.equal(metadata.SourceCommit, capture.source_commit);
    assert.ok(['Linux', 'Windows', 'Darwin'].includes(metadata.Platform), `${name}: missing actual platform`);
    assert.equal(metadata.Content, 'Synthetic demonstration; no personal data');
  }
});
