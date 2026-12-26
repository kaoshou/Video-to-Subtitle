/* SCORM 1.2 bridge. Only loaded by the ZIP edition of the player. */
(async () => {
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

    const embedded = window.self !== window.top;
    if (embedded) document.body.classList.add('lesson-embedded');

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
    // Moodle has no portable attempt number in SCORM 1.2. Bind pending data
    // to a nonce returned by this learner's LMS record, never to a URL alone.
    const validId = value => /^[a-f0-9]{32}$/.test(value);
    function nonce() {
        return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    }
    let learner = '', attempt = '', confirmed = '';
    function segments() { return btoa(String.fromCharCode(...bits)); }
    function loadSegments(data, requireSuperset = false) {
        const bytes = atob(data);
        if (bytes.length !== bits.length) throw Error();
        if (requireSuperset && bits.some((byte, i) => byte & ~bytes.charCodeAt(i))) throw Error();
        for (let i = 0; i < bytes.length; i++) {
            const added = bytes.charCodeAt(i) & ~bits[i];
            bits[i] |= added;
            for (let n = added; n; n &= n - 1) count++;
        }
    }
    function readOnly(message) {
        status.textContent = message;
        window.addEventListener('pagehide', () => {
            try { api.LMSFinish(''); } catch { /* read-only */ }
        }, {once:true});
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
            return readOnly((mode === 'browse' ? '預覽' : '複習') + '模式 · 不記錄本次播放');
        }
        lessonStatus = read('cmi.core.lesson_status');
        // total_time is read-only and includes previous sessions in this attempt.
        // A saved checkpoint can be newer if the previous tab closed before LMSFinish.
        try { priorSeconds = parseTime(read('cmi.core.total_time')); } catch { /* use checkpoint */ }
        const saved = read('cmi.suspend_data');
        if (saved.startsWith(prefix) || saved.startsWith(legacyPrefix)) {
            const [data, checkpoint, position, token, revision] = saved.slice(prefix.length).split('|');
            if (saved.startsWith(prefix)) priorSeconds = Math.max(priorSeconds, parseTime(checkpoint));
            loadSegments(data);
            // The old bookmark held seconds. New bookmarks are for teachers;
            // keep sub-second precision in suspend_data for exact resume.
            const previous = Number(position || read('cmi.core.lesson_location'));
            if (Number.isFinite(previous) && previous > 0) location = previous;
            if (validId(token) && validId(revision)) {
                attempt = token;
                confirmed = revision;
            }
        } else if (/^v[12]:[^:]+:/.test(saved)) {
            // Re-exporting creates a new package ID. An LMS may retain the
            // previous attempt, whose coverage and grade belong to that ZIP.
            return readOnly('教材版本已更換，本次僅供預覽。請從平台開始新嘗試，或請老師建立新活動。');
        }
        try { learner = read('cmi.core.student_id'); } catch { /* optional on some hosts */ }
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
    // Only pending playback is cached. Do not put a Moodle login, name or
    // course title in storage. Missing storage/crypto must not block the LMS.
    // A second browser tab reads the LMS snapshot at launch. Never let it
    // write that stale snapshot back, including via LMSFinish on pagehide.
    let releaseWriter;
    async function claimWriter(scope) {
        if (!navigator.locks?.request) return true;
        return new Promise(resolve => {
            navigator.locks.request(scope, {ifAvailable: true}, lock => {
                if (!lock) { resolve(false); return; }
                return new Promise(release => {
                    releaseWriter = release;
                    resolve(true);
                });
            }).catch(() => resolve(true)); // Keep LMS support in restricted frames.
        });
    }
    async function scopedKey(...parts) {
        const bytes = new TextEncoder().encode(JSON.stringify(parts));
        const digest = await crypto.subtle.digest('SHA-256', bytes);
        return btoa(String.fromCharCode(...new Uint8Array(digest)));
    }
    let cacheKey = '', cached = '', recovered = false;
    // A commit may have reached the LMS even if its response never arrived.
    const pendingRevisions = [];
    const cachePrefix = 'vts.scorm.pending.';
    const lifetime = 7 * 86400000;
    if (!attempt) attempt = nonce();
    if (learner && window.crypto?.subtle && window.TextEncoder) {
        try {
            const writerKey = await scopedKey(packageId, learner);
            if (!await claimWriter('vts.scorm.writer.' + writerKey)) {
                status.textContent = '另一個分頁正在記錄，本頁僅供預覽。請關閉原分頁後，從平台重新開啟教材。';
                return;
            }
            cacheKey = cachePrefix + await scopedKey(packageId, attempt, learner);
            const store = window.localStorage;
            for (let i = store.length - 1; i >= 0; i--) {
                const key = store.key(i);
                if (!key?.startsWith(cachePrefix)) continue;
                const row = store.getItem(key);
                try {
                    const data = JSON.parse(row);
                    if (!(data.expires > Date.now() && data.expires <= Date.now() + lifetime)) {
                        store.removeItem(key);
                        continue;
                    }
                    if (key !== cacheKey || !confirmed) continue;
                    // Only a checkpoint from this backup's own upload history
                    // may advance its base. Independent LMS writes always win.
                    const ownUpload = Array.isArray(data.pending) && data.pending.includes(confirmed);
                    if ((data.base !== confirmed && !ownUpload) || !Number.isFinite(data.seconds) ||
                        data.seconds + .01 < priorSeconds || data.seconds > 35999999.99 ||
                        !Number.isFinite(data.position) || data.position < 0 ||
                        data.position > window.VTS_PLAYER_CONFIG.duration + 1 ||
                        typeof data.bits !== 'string' || data.bits.length !== 3336) {
                        store.removeItem(key);
                        continue;
                    }
                    loadSegments(data.bits, true);
                    priorSeconds = Math.max(priorSeconds, data.seconds);
                    location = data.position;
                    recovered = true;
                    cached = row;
                } catch { store.removeItem(key); }
            }
        } catch { cacheKey = ''; }
    }
    learner = '';
    function backup(data) {
        if (!cacheKey || !confirmed || !dirty || finished) return false;
        try {
            // A different tab may have progressed from a later server save.
            const previous = localStorage.getItem(cacheKey);
            if (previous && previous !== cached) {
                const other = JSON.parse(previous);
                if (other.expires > Date.now() &&
                    (other.base !== confirmed || other.seconds > priorSeconds + elapsed)) return false;
            }
            const row = JSON.stringify({base:confirmed, expires:Date.now() + lifetime,
                pending:pendingRevisions, bits:data || segments(), seconds:priorSeconds + elapsed, position:location});
            localStorage.setItem(cacheKey, row);
            cached = row;
            return true;
        } catch { return false; }
    }
    function forgetBackup() {
        if (!cached) return;
        try {
            if (localStorage.getItem(cacheKey) === cached) localStorage.removeItem(cacheKey);
            cached = '';
        } catch { /* an expired or superseded backup is ignored on read */ }
    }
    let playing = false, last = null;
    let runWall = 0, runMedia = 0;
    function resetClock() { runWall = runMedia = 0; }
    function el(tag, cls, text) {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text) node.textContent = text;
        if (tag === 'button') node.type = 'button';
        return node;
    }
    const meter = el('progress', 'sr-only');
    meter.max = 100;
    meter.setAttribute('aria-label', '已觀看比例');
    const coverage = el('span');
    const timerLabel = el('span');
    timerLabel.setAttribute('role', 'timer');
    const summary = el('div', 'lesson-coverage');
    const track = el('div', 'lesson-track');
    const slider = el('input');
    slider.type = 'range';
    slider.step = 'any';
    slider.setAttribute('aria-label', '觀看軌跡，使用方向鍵跳轉影片');
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    svg.setAttribute('viewBox', '0 0 ' + units + ' 1');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('preserveAspectRatio','none');
    const path = document.createElementNS(svg.namespaceURI,'path');
    svg.append(path);
    track.append(svg, slider);
    summary.append(coverage, timerLabel, meter, track, status);
    const actions = el('div','lesson-actions');
    const catchup = el('button','lesson-catchup','補看');
    const toggle = el('button','lesson-details-toggle','紀錄');
    toggle.setAttribute('aria-label','學習紀錄');
    toggle.setAttribute('aria-expanded','false');
    toggle.setAttribute('aria-controls','lesson-details');
    actions.append(catchup, toggle);
    bar.append(summary, actions);
    const coveragePercent = () => Math.floor(count * 100 / units);
    const duration = () => Number.isFinite(video.duration) ? video.duration : Number(window.VTS_PLAYER_CONFIG.duration) || 0;
    const stamp = n => n >= 3600 ? displayTime(n) : Math.floor(n / 60) + ':' + pad(Math.floor(n % 60));
    const watched = i => !!(bits[i >> 3] & (1 << (i % 8)));
    let firstGap = null, painted = -1;
    // One path for the actual covered intervals, independent of the playhead.
    function paintTrack() {
        if (painted === count) return;
        painted = count;
        let i = 0, cursor = 0, drawing = '';
        firstGap = null;
        while (i < units) {
            while (i < units && !watched(i)) i++;
            if (i === units) break;
            if (cursor < i && firstGap === null) firstGap = cursor;
            const start = i;
            while (i < units && watched(i)) i++;
            drawing += 'M' + start + ' 0H' + i + 'V1H' + start + 'Z';
            cursor = i;
        }
        path.setAttribute('d',drawing);
        if (firstGap === null && document.activeElement === catchup) slider.focus();
        catchup.hidden = firstGap === null;
    }
    function describe(pos) {
        const unit = Math.min(units - 1, Math.floor(pos / duration() * units));
        return stamp(pos) + ' · ' + (watched(unit) ? '已觀看' : '未觀看');
    }
    function updatePosition() {
        const total = duration();
        slider.disabled = !(total > 0);
        if (slider.disabled) return;
        slider.max = String(total);
        slider.value = String(video.currentTime);
        slider.setAttribute('aria-valuetext',describe(video.currentTime) + '，全長 ' + stamp(total));
        if (firstGap !== null) {
            const target = stamp(total * firstGap / units);
            catchup.title = '補看第一段漏看的內容，從 ' + target + ' 開始';
            catchup.setAttribute('aria-label', catchup.title);
        }
    }
    function seekTo(position) {
        resumeTarget = boundary = last = null;
        resetClock();
        video.currentTime = Math.max(0, Math.min(duration(), position));
        updatePosition();
    }
    slider.addEventListener('input', () => seekTo(slider.valueAsNumber));
    slider.addEventListener('keydown', event => {
        if (event.altKey || event.ctrlKey || event.metaKey) return;
        const step = {ArrowLeft:-1, ArrowRight:1, ArrowDown:-1, ArrowUp:1}[event.key];
        if (typeof step !== 'number') return;
        event.preventDefault();
        event.stopPropagation();
        seekTo(slider.valueAsNumber + step);
    });
    slider.addEventListener('pointermove', event => {
        if (event.pointerType !== 'mouse' || slider.disabled) return;
        const rect = svg.getBoundingClientRect();
        if (!rect.width) return;
        const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
        timerLabel.textContent = describe(ratio * duration());
        timerLabel.classList.add('is-preview');
    });
    slider.addEventListener('pointerleave', () => {
        timerLabel.classList.remove('is-preview');
        renderCoverage();
    });
    video.addEventListener('loadedmetadata', updatePosition);
    video.addEventListener('timeupdate', updatePosition);
    video.addEventListener('seeked', updatePosition);
    function renderCoverage() {
        const time = '累積閱讀 ' + displayTime(priorSeconds + elapsed);
        if (!timerLabel.classList.contains('is-preview') && timerLabel.textContent !== time) timerLabel.textContent = time;
        paintTrack();
        updatePosition();
        if (!details.hidden) renderDetails();
        const percent = coveragePercent();
        if (coverage.textContent && meter.value === percent) return;
        meter.value = percent;
        coverage.textContent = '已觀看 ' + percent + '%';
        coverage.prepend(sync);
    }
    const details = el('section','lesson-details');
    details.id = 'lesson-details';
    details.hidden = true;
    details.setAttribute('aria-label','學習紀錄');
    const fields = el('dl');
    function metric(label) {
        const item = el('div'), output = el('dd');
        item.append(el('dt','',label), output);
        fields.append(item);
        return output;
    }
    const sessionTime = metric('本次閱讀');
    const totalTime = metric('累積閱讀');
    const proportion = metric('已觀看');
    const transfer = metric('同步狀態');
    const hint = el('p');
    const foot = el('div','lesson-options');
    foot.append(hint);
    details.append(fields, foot);
    bar.parentElement.after(details);
    let lastUpload = '';
    function renderDetails() {
        sessionTime.textContent = displayTime(elapsed);
        totalTime.textContent = displayTime(priorSeconds + elapsed);
        proportion.textContent = coveragePercent() + '%';
        transfer.textContent = sync.classList.contains('pending') ? sync.title :
            dirty ? '等待送出' : lastUpload ? lastUpload + ' 已送出' : '已讀取平台紀錄';
        hint.textContent = firstGap === null ? '深綠色代表看過的片段。可點選軌跡跳轉，或用方向鍵微調。' :
            '第一段漏看的內容從 ' + stamp(duration() * firstGap / units) + ' 開始。按「補看」即可播放。';
    }
    function expand(show) {
        details.hidden = !show;
        toggle.setAttribute('aria-expanded', String(show));
        if (show) renderDetails();
    }
    toggle.onclick = () => expand(details.hidden);
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && !details.hidden && (details.contains(event.target) || bar.contains(event.target))) {
            expand(false);
            toggle.focus();
        }
    });
    if (embedded) {
        const label = el('label');
        const compact = el('input');
        compact.type = 'checkbox';
        label.append(compact,'隱藏教材標題');
        compact.onchange = () => document.body.classList.toggle('lesson-minimal',compact.checked);
        foot.append(label);
    }
    if (document.fullscreenEnabled && document.documentElement.requestFullscreen) {
        const wide = el('button','lesson-wide','全螢幕閱讀');
        wide.onclick = async () => {
            try {
                if (document.fullscreenElement) await document.exitFullscreen();
                else await document.documentElement.requestFullscreen();
                expand(false);
                toggle.focus();
            } catch { wide.textContent = '平台未允許全螢幕'; }
        };
        document.addEventListener('fullscreenchange', () => {
            wide.textContent = document.fullscreenElement ? '離開全螢幕' : '全螢幕閱讀';
        });
        foot.append(wide);
    }
    // The first playing event can arrive a few frames after the first sample.
    // Keep only a contiguous boundary, never bridge a seek or a hidden tab.
    let boundary = video.currentTime;
    let resumeTarget = null;
    const resume = el('button','lesson-resume');
    function playFrom(target) {
        resetClock();
        boundary = last = null;
        resumeTarget = target;
        video.currentTime = target;
        if (document.activeElement === resume) slider.focus();
        resume.remove();
        video.play().catch(() => video.focus());
    }
    catchup.onclick = () => {
        if (firstGap !== null) playFrom(duration() * firstGap / units);
    };
    function offerResume() {
        if (started || !(location > 0 && location < video.duration)) return;
        resume.textContent = '從 ' + stamp(location) + ' 繼續';
        resume.onclick = () => playFrom(location);
        actions.prepend(resume);
    }
    video.addEventListener('loadedmetadata', offerResume);
    offerResume();

    // Keep the objective separate from the optional gradebook score. Never
    // take over an objective reserved by another authoring tool.
    function viewingObjective() {
        try {
            const size = Number(api.LMSGetValue('cmi.objectives._count') || 0);
            if (!Number.isInteger(size) || size < 0 || size > 100) return null;
            for (let i = 0; i < size; i++) {
                if (api.LMSGetValue('cmi.objectives.' + i + '.id') === 'ViewingPercent') return i;
            }
            return size;
        } catch { return null; }
    }
    const objective = viewingObjective();
    function reportObjective() {
        if (objective === null) return;
        try {
            const key = 'cmi.objectives.' + objective;
            // Register the ID with the first checkpoint. If the first playback
            // write is lost, later deltas can otherwise contain a nameless score.
            if (ok(api.LMSSetValue(key + '.id', 'ViewingPercent')) && count) {
                api.LMSSetValue(key + '.score.raw', String(coveragePercent()));
            }
        } catch { /* optional data model, bookmark still includes coverage */ }
    }
    function reportScore() {
        if (scormReportScore !== true || !count) return true;
        try {
            // Repair a missed grade on re-entry from an actual checkpoint.
            // Neither an empty lesson nor a higher existing grade is a repair.
            if (!started && !recovered) {
                const grade = api.LMSGetValue('cmi.core.score.raw');
                if (grade !== '' && Number(grade) >= coveragePercent()) return true;
            }
            api.LMSSetValue('cmi.core.score.min', '0');
            api.LMSSetValue('cmi.core.score.max', '100');
            return ok(api.LMSSetValue('cmi.core.score.raw', String(coveragePercent())));
        } catch {
            return false;
        }
    }

    const sync = document.createElement('span');
    sync.className = 'lesson-sync';
    sync.setAttribute('role', 'img');
    function showSync(label, warning=false) {
        sync.title = label;
        sync.setAttribute('aria-label', label);
        sync.classList.toggle('pending', warning);
        if (!details.hidden) renderDetails();
    }
    let retry = 0, uncertain = null, lastSent = null;
    let lastStatus = lessonStatus, completionUncertain = false;
    let disconnected = navigator.onLine === false;
    function offlineNotice(saved) {
        const message = saved ? '已暫存於本機，尚未同步，連線後自動重試' : '網路中斷，尚未同步，請勿關閉教材';
        if (status.textContent !== message) status.textContent = message;
        showSync(saved ? '已暫存於本機' : '尚未同步', true);
    }
    function save() {
        if (finished || !dirty) return;
        if (reachedThreshold()) lessonStatus = 'completed';
        const data = segments();
        // Do not let a known offline write consume the LMS delta cache.
        if (disconnected) return offlineNotice(backup(data));
        const seconds = priorSeconds + elapsed;
        const percent = coveragePercent();
        const revision = nonce();
        pendingRevisions.push(revision);
        if (pendingRevisions.length > 8) pendingRevisions.shift();
        const backedUp = backup(data);
        const bookmark = '續播 ' + displayTime(location) + '｜累積閱讀 ' + displayTime(seconds) +
            '｜已觀看 ' + percent + '%' + (retry ? '｜重送 ' + retry : '');
        try {
            // Moodle collects deltas before sending the HTTP request. A new
            // revision and bookmark force a real retry even when paused.
            const values = {
                'cmi.core.lesson_status': lessonStatus,
                'cmi.core.session_time': timeSpan(elapsed),
                'cmi.core.lesson_location': bookmark,
                'cmi.suspend_data': [prefix + data, timeSpan(seconds), location, attempt, revision].join('|'),
                'cmi.core.exit': complete() ? '' : 'suspend'
            };
            for (const [key, value] of Object.entries(values)) {
                if (ok(api.LMSSetValue(key, value))) continue;
                if (key === 'cmi.core.lesson_location' && ok(api.LMSSetValue(key, String(location)))) continue;
                throw Error();
            }
            reportObjective();
            const scored = reportScore();
            if (!ok(api.LMSCommit(''))) throw Error();
            confirmed = revision;
            pendingRevisions.length = 0;
            lastStatus = lessonStatus;
            lastUpload = new Date().toLocaleTimeString('zh-TW', {hour12: false});
            retry = 0;
            dirty = !scored;
            forgetBackup();
            if (uncertain !== percent) uncertain = null;
            lastSent = percent;
            // An unchanged numeric field can still have been omitted from
            // Moodle's retry. Reconcile with the server on the next launch.
            let message = hasThreshold ? (complete() ? '已完成' : '目標 ' + scormThreshold + '%') : '';
            if (completionUncertain) {
                const extra = !scored || uncertain !== null ? (scormReportScore ? '與成績' : '與觀看比例') : '';
                message = '完成狀態' + extra + '待確認，請重新開啟教材';
            } else if (!scored) message = '進度已存，成績未同步';
            else if (uncertain !== null) {
                message = scormReportScore ? '進度已送出，成績待確認，請重新開啟教材' :
                    '進度已送出，觀看比例待確認，請重新開啟教材';
            }
            if (status.textContent !== message) status.textContent = message;
            showSync(message || '進度已送出', !scored || uncertain !== null || completionUncertain);
        } catch {
            retry++;
            // Moodle's delta cache may omit the same status from every retry.
            // A later score increase cannot confirm a lost completion change.
            if (lessonStatus !== lastStatus) completionUncertain = true;
            if (count && lastSent !== percent) uncertain = percent;
            status.textContent = backedUp ? '已暫存於本機，尚未同步，將重試' : '尚未同步，將重試，請勿關閉教材';
            showSync('進度尚未同步', true);
        }
    }
    renderCoverage();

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
    // Reading an unchanged checkpoint must not invalidate another device's
    // pending backup. Reconcile missing numeric fields after a lost commit.
    if (confirmed && !recovered && !reachedThreshold()) {
        const stale = key => {
            try {
                const raw = api.LMSGetValue(key);
                return raw === '' || Number(raw) < coveragePercent();
            } catch { return false; }
        };
        dirty = count > 0 && ((scormReportScore && stale('cmi.core.score.raw')) ||
            (objective !== null && stale('cmi.objectives.' + objective + '.score.raw')));
        if (!dirty) {
            if (hasThreshold) status.textContent = complete() ? '已完成' : '目標 ' + scormThreshold + '%';
            showSync('已讀取平台紀錄');
        }
    }
    save();
    const timer = setInterval(save, 15000);
    const localTimer = setInterval(() => backup(), 5000);
    window.addEventListener('online', () => {
        if (finished) return;
        disconnected = false;
        sample();
        save();
    });
    window.addEventListener('offline', () => {
        if (finished) return;
        disconnected = true;
        sample();
        dirty = true;
        offlineNotice(backup());
    });
    function finish() {
        if (finished) return;
        clearInterval(timer);
        clearInterval(localTimer);
        sample();
        save();
        finished = true;
        releaseWriter?.();
        try {
            if (!ok(api.LMSFinish(''))) throw Error();
        } catch { status.textContent = '結束時未同步，請回到課程確認紀錄。'; }
    }
    window.addEventListener('pagehide', finish);
    window.addEventListener('pageshow', event => {
        if (event.persisted && finished) {
            expand(false);
            bar.replaceChildren(status);
            status.textContent = '本次紀錄已結束，請從課程重新開啟。';
        }
    });
    window.addEventListener('unload', finish);
})();
