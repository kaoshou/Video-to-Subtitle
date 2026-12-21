/* SCORM 1.2 bridge. Only loaded by the ZIP edition of the player. */
(() => {
    'use strict';
    const video = document.getElementById('course-video');
    const {packageId, scormThreshold} = window.VTS_PLAYER_CONFIG;
    const bar = document.createElement('div');
    bar.className = 'lesson-progress';
    const status = document.createElement('span');
    status.setAttribute('role', 'status');
    bar.append(status);
    document.querySelector('main header').append(bar);

    function findAPI(frame) {
        for (let i = 0; frame && i < 32; i++) {
            try {
                if (typeof frame.API?.LMSInitialize === 'function') return frame.API;
                if (frame.parent === frame) break;
                frame = frame.parent;
            } catch { break; }
        }
    }
    const api = findAPI(window) || findAPI(window.opener);
    const ok = value => String(value).toLowerCase() === 'true';
    const pad = (value, width = 2) => String(value).padStart(width, '0');
    function timeSpan(seconds) {
        const cs = Math.min(3599999999, Math.round(seconds * 100));
        return pad(Math.floor(cs / 360000), 4) + ':' + pad(Math.floor(cs / 6000) % 60) +
            ':' + pad(Math.floor(cs / 100) % 60) + '.' + pad(cs % 100);
    }

    // 20,000 equal portions in 2,500 bytes, under 4,096 characters after base64.
    const bits = new Uint8Array(2500);
    const units = bits.length * 8;
    let count = 0;
    let lessonStatus, location = 0;
    const prefix = 'v1:' + packageId + ':';
    if (!api) {
        status.textContent = '預覽模式 · 未連線至學習平台，不記錄觀看進度。';
        return;
    }
    let initialized = false;
    try {
        initialized = ok(api.LMSInitialize(''));
        if (!initialized) throw Error();
        const read = key => {
            const value = api.LMSGetValue(key);
            const error = api.LMSGetLastError?.();
            if (error != null && !['0','403'].includes(String(error))) throw Error();
            return value || '';
        };
        const mode = read('cmi.core.lesson_mode');
        if (mode === 'browse' || mode === 'review') {
            status.textContent = (mode === 'browse' ? '預覽' : '複習') + '模式 · 不記錄本次播放';
            window.addEventListener('pagehide', () => {
                try { api.LMSFinish(''); } catch { /* read-only */ }
            }, {once:true});
            return;
        }
        lessonStatus = read('cmi.core.lesson_status');
        const saved = read('cmi.suspend_data');
        if (saved.startsWith(prefix)) {
            const bytes = atob(saved.slice(prefix.length));
            if (bytes.length !== bits.length) throw Error();
            for (let i = 0; i < bytes.length; i++) {
                bits[i] = bytes.charCodeAt(i);
                for (let n = bits[i]; n; n &= n - 1) count++;
            }
            const previous = Number(read('cmi.core.lesson_location'));
            if (Number.isFinite(previous) && previous > 0) location = previous;
        }
    } catch {
        status.textContent = '無法讀取學習平台紀錄 · 本次播放不會同步，請從課程重新開啟。';
        if (initialized) {
            try { api.LMSFinish(''); } catch { /* no writable session */ }
        }
        return;
    }
    const complete = () => ['completed', 'passed'].includes(lessonStatus);
    if (!complete()) lessonStatus = 'incomplete';
    let elapsed = 0, finished = false, dirty = true, started = false;
    let playing = false, last = null;
    let runWall = 0, runMedia = 0;
    function resetClock() { runWall = runMedia = 0; }
    const meter = document.createElement('progress');
    meter.max = 100;
    meter.setAttribute('aria-label', '已觀看比例');
    const coverage = document.createElement('span');
    const summary = document.createElement('div');
    summary.className = 'lesson-coverage';
    summary.append(coverage, status, meter);
    bar.append(summary);
    function renderCoverage() {
        const percent = Math.floor(count * 100 / units);
        if (coverage.textContent && meter.value === percent) return;
        meter.value = percent;
        coverage.textContent = '已觀看 ' + percent + '%';
    }
    renderCoverage();
    // The first playing event can arrive a few frames after the first sample.
    // Keep only a contiguous boundary, never bridge a seek or a hidden tab.
    let boundary = video.currentTime;
    const resume = document.createElement('button');
    function offerResume() {
        if (started || !(location > 0 && location < video.duration)) return;
        resume.type = 'button';
        resume.textContent = '從 ' + Math.floor(location / 60) + ':' + pad(Math.floor(location % 60)) + ' 繼續';
        resume.onclick = () => {
            video.currentTime = location;
            resume.remove();
            video.play().catch(() => video.focus());
        };
        bar.append(resume);
    }
    video.addEventListener('loadedmetadata', offerResume);
    offerResume();

    function save() {
        if (finished || !dirty) return;
        if (!complete() && count * 100 >= scormThreshold * units) lessonStatus = 'completed';
        try {
            const values = {
                'cmi.core.lesson_status': lessonStatus,
                'cmi.core.session_time': timeSpan(elapsed),
                'cmi.core.lesson_location': String(location),
                'cmi.suspend_data': prefix + btoa(String.fromCharCode(...bits)),
                'cmi.core.exit': complete() ? '' : 'suspend'
            };
            for (const [key, value] of Object.entries(values)) {
                if (!ok(api.LMSSetValue(key, value))) throw Error();
            }
            if (!ok(api.LMSCommit(''))) throw Error();
            dirty = false;
            const message = complete() ? '已完成' : '目標 ' + scormThreshold + '%';
            if (status.textContent !== message) status.textContent = message;
        } catch {
            status.textContent = '尚未同步，將重試';
        }
    }

    function snapshot() {
        return {at: performance.now(), pos: video.currentTime, rate: video.playbackRate};
    }
    function sample() {
        if (!playing || !last || finished || video.seeking) return;
        const before = last;
        last = snapshot();
        const wall = (last.at - before.at) / 1000;
        const delta = last.pos - before.pos;
        const duration = video.duration;
        if (!(wall > 0 && wall <= 5 && before.rate > 0 && delta > 0 &&
              delta <= wall * before.rate + 0.2 && Number.isFinite(duration) && duration > 0)) {
            resetClock();
            return;
        }
        // Event delivery can lag and catch up. Bound the entire uninterrupted run
        // by both clocks instead of subtracting that jitter at every sample.
        const credited = Math.min(runWall, runMedia);
        runWall += wall;
        runMedia += delta / before.rate;
        elapsed += Math.min(runWall, runMedia) - credited;
        location = last.pos;
        dirty = true;
        const start = Math.max(0, Math.round(before.pos / duration * units));
        const end = Math.min(units, Math.round(last.pos / duration * units));
        for (let i = start; i < end; i++) {
            const flag = 1 << (i % 8);
            if (!(bits[i >> 3] & flag)) {
                bits[i >> 3] |= flag;
                count++;
            }
        }
        renderCoverage();
        if (!complete() && count * 100 >= scormThreshold * units) save();
    }
    video.addEventListener('playing', () => {
        if (playing && last) sample();
        resetClock();
        started = playing = true;
        resume.remove();
        last = document.hidden ? null : snapshot();
        if (last && boundary !== null && last.pos >= boundary && last.pos - boundary < 0.2) {
            last.pos = boundary;
        }
        boundary = null;
    });
    video.addEventListener('timeupdate', sample);
    video.addEventListener('ratechange', () => {
        sample();
        resetClock();
        if (last) last = snapshot();
    });
    video.addEventListener('seeking', () => { resetClock(); boundary = last = null; });
    video.addEventListener('seeked', () => {
        boundary = playing || document.hidden ? null : video.currentTime;
        if (playing && !document.hidden) last = snapshot();
    });
    for (const name of ['pause', 'ended', 'waiting', 'error']) {
        video.addEventListener(name, () => {
            sample();
            boundary = document.hidden || video.seeking ? null : video.currentTime;
            playing = false;
            last = null;
            if (name !== 'waiting') save();
        });
    }
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            sample();
            resetClock();
            boundary = last = null;
            save();
        } else if (playing) last = snapshot();
    });
    save();
    const timer = setInterval(save, 15000);
    function finish() {
        if (finished) return;
        clearInterval(timer);
        sample();
        save();
        finished = true;
        try {
            if (!ok(api.LMSFinish(''))) throw Error();
        } catch { status.textContent = '結束時未同步，請回到課程確認紀錄。'; }
    }
    window.addEventListener('pagehide', finish);
    window.addEventListener('pageshow', event => {
        if (event.persisted && finished) {
            bar.replaceChildren(status);
            status.textContent = '本次紀錄已結束，請從課程重新開啟。';
        }
    });
    window.addEventListener('unload', finish);
})();
