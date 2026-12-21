/* SCORM 1.2 bridge. Only loaded by the ZIP edition of the player. */
(() => {
    'use strict';
    const video = document.getElementById('course-video');
    const {packageId, scormThreshold, scormReportScore} = window.VTS_PLAYER_CONFIG;
    const hasThreshold = Number.isInteger(scormThreshold) && scormThreshold > 0 && scormThreshold <= 100;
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
    let lessonStatus, location = 0, priorSeconds = 0;
    const prefix = 'v2:' + packageId + ':';
    const legacyPrefix = 'v1:' + packageId + ':';
    function parseTime(value) {
        const parts = /^(\d{1,4}):([0-5]\d):([0-5]\d(?:\.\d{1,2})?)$/.exec(value);
        return parts ? Number(parts[1]) * 3600 + Number(parts[2]) * 60 + Number(parts[3]) : 0;
    }
    function displayTime(seconds) {
        const whole = Math.floor(seconds);
        return pad(Math.floor(whole / 3600)) + ':' + pad(Math.floor(whole / 60) % 60) + ':' + pad(whole % 60);
    }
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
        // total_time is read-only and includes previous sessions in this attempt.
        // A saved checkpoint can be newer if the previous tab closed before LMSFinish.
        try { priorSeconds = parseTime(read('cmi.core.total_time')); } catch { /* use checkpoint */ }
        const saved = read('cmi.suspend_data');
        if (saved.startsWith(prefix) || saved.startsWith(legacyPrefix)) {
            const [data, checkpoint] = saved.slice(prefix.length).split('|');
            const bytes = atob(data);
            if (saved.startsWith(prefix)) priorSeconds = Math.max(priorSeconds, parseTime(checkpoint));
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
    // Moodle may auto-complete "not attempted" on finish. Keep a resumable
    // attempt open when no threshold was requested. Never undo a prior pass.
    if (!complete()) lessonStatus = 'incomplete';
    const reachedThreshold = () => hasThreshold && !complete() && count * 100 >= scormThreshold * units;
    let elapsed = 0, finished = false, dirty = true, started = false;
    let playing = false, last = null;
    let runWall = 0, runMedia = 0;
    function resetClock() { runWall = runMedia = 0; }
    const meter = document.createElement('progress');
    meter.max = 100;
    meter.setAttribute('aria-label', '已觀看比例');
    const coverage = document.createElement('span');
    const timerLabel = document.createElement('span');
    timerLabel.setAttribute('role', 'timer');
    const summary = document.createElement('div');
    summary.className = 'lesson-coverage';
    summary.append(coverage, timerLabel, meter, status);
    bar.append(summary);
    const coveragePercent = () => Math.floor(count * 100 / units);
    function renderCoverage() {
        const time = '累積閱讀 ' + displayTime(priorSeconds + elapsed);
        if (timerLabel.textContent !== time) timerLabel.textContent = time;
        const percent = coveragePercent();
        if (coverage.textContent && meter.value === percent) return;
        meter.value = percent;
        coverage.textContent = '已觀看 ' + percent + '%';
    }
    renderCoverage();
    // The first playing event can arrive a few frames after the first sample.
    // Keep only a contiguous boundary, never bridge a seek or a hidden tab.
    let boundary = video.currentTime;
    let resumeTarget = null;
    const resume = document.createElement('button');
    function offerResume() {
        if (started || !(location > 0 && location < video.duration)) return;
        resume.type = 'button';
        resume.textContent = '從 ' + Math.floor(location / 60) + ':' + pad(Math.floor(location % 60)) + ' 繼續';
        resume.onclick = () => {
            resumeTarget = location;
            video.currentTime = location;
            resume.remove();
            video.play().catch(() => video.focus());
        };
        bar.append(resume);
    }
    video.addEventListener('loadedmetadata', offerResume);
    offerResume();

    function reportScore() {
        // Opening the lesson alone must not create or reset a grade.
        if (scormReportScore !== true || !started || !count) return true;
        try {
            api.LMSSetValue('cmi.core.score.min', '0');
            api.LMSSetValue('cmi.core.score.max', '100');
            return ok(api.LMSSetValue('cmi.core.score.raw', String(coveragePercent())));
        } catch {
            return false;
        }
    }

    function save() {
        if (finished || !dirty) return;
        if (reachedThreshold()) lessonStatus = 'completed';
        try {
            const values = {
                'cmi.core.lesson_status': lessonStatus,
                'cmi.core.session_time': timeSpan(elapsed),
                'cmi.core.lesson_location': String(location),
                'cmi.suspend_data': prefix + btoa(String.fromCharCode(...bits)) + '|' + timeSpan(priorSeconds + elapsed),
                'cmi.core.exit': complete() ? '' : 'suspend'
            };
            for (const [key, value] of Object.entries(values)) {
                if (!ok(api.LMSSetValue(key, value))) throw Error();
            }
            // Commit the resume data even if the LMS rejected the grade.
            const scored = reportScore();
            if (!ok(api.LMSCommit(''))) throw Error();
            dirty = !scored;
            if (!scored) {
                status.textContent = '進度已存，成績未同步';
                return;
            }
            const message = hasThreshold ? (complete() ? '已完成' : '目標 ' + scormThreshold + '%') : '';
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
        if (reachedThreshold()) save();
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
        // Playback may already have advanced by the time the browser fires
        // seeked. Anchor only the explicit resume action to the saved position.
        const target = resumeTarget;
        resumeTarget = null;
        const pos = video.currentTime;
        const start = target !== null && pos >= target && pos - target < 0.2 ? target : pos;
        boundary = playing || document.hidden ? null : start;
        if (playing && !document.hidden) last = {...snapshot(), pos: start};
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
            resumeTarget = null;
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
