/* GoWild Scanner back office. Plain JavaScript, no libraries. */
(() => {
    'use strict';

    const root = document.getElementById('app');
    const REFRESH_SECONDS = 20;
    const TABS = [['overview', 'Overview'], ['scanner', 'Scanner'], ['donations', 'Donations'],
                  ['usage', 'Usage'], ['settings', 'Settings']];
    const CITY = {
        DEN: 'Denver', LAX: 'Los Angeles', LAS: 'Las Vegas', MCO: 'Orlando', ATL: 'Atlanta', PHX: 'Phoenix',
        MIA: 'Miami', DFW: 'Dallas/Fort Worth', ORD: "Chicago O'Hare", IAH: 'Houston', SFO: 'San Francisco',
        SEA: 'Seattle', EWR: 'Newark', BOS: 'Boston', DCA: 'Washington Reagan', TPA: 'Tampa', ABQ: 'Albuquerque',
        ALB: 'Albany', ANC: 'Anchorage', AUA: 'Aruba', AUS: 'Austin', BDL: 'Hartford', BNA: 'Nashville',
        BOI: 'Boise', BUF: 'Buffalo', BWI: 'Baltimore', CHS: 'Charleston', CLE: 'Cleveland', CLT: 'Charlotte',
        CMH: 'Columbus', CUN: 'Cancun', CVG: 'Cincinnati', DTW: 'Detroit', FLL: 'Fort Lauderdale',
        IND: 'Indianapolis', JAX: 'Jacksonville', MCI: 'Kansas City', MKE: 'Milwaukee', MSP: 'Minneapolis',
        MSY: 'New Orleans', OAK: 'Oakland', ONT: 'Ontario', PBI: 'West Palm Beach', PDX: 'Portland',
        PHL: 'Philadelphia', PIT: 'Pittsburgh', RDU: 'Raleigh', RSW: 'Fort Myers', SAN: 'San Diego',
        SAV: 'Savannah', SJU: 'San Juan', SLC: 'Salt Lake City', SMF: 'Sacramento', SNA: 'Orange County',
        STL: 'St. Louis',
    };
    const LIMITS = {   // the same limits the server checks
        popular_minutes: [1, 120], all_minutes: [5, 1440], popular_routes: [0, 200], tabs: [1, 8],
        searches_per_hour: [0, 3600],
        max_age_minutes: [5, 1440], max_fare: [0, 2000], donate_amount: [1, 500],
    };

    let state = null;        // the last answer from /api/admin/state
    let main = null;
    let stampEl = null;
    let minPassword = 10;
    let dirty = false;       // someone is part-way through typing in a form
    let confirming = false;  // the "turn the scanner on?" box is open
    let failed = false;      // the last refresh did not get through
    let loadedAt = null;
    let timer = null;
    let redraws = [];        // charts to draw again when the window changes size
    const folds = {};        // which "show more" sections are open

    // ── building blocks ──────────────────────────────────────────────────

    function add(el, kids) {
        for (const kid of kids) {
            if (kid == null || kid === false) continue;
            if (Array.isArray(kid)) add(el, kid);
            else el.appendChild(kid.nodeType ? kid : document.createTextNode(String(kid)));
        }
    }

    function h(tag, props, ...kids) {
        const el = document.createElement(tag);
        let value;
        for (const [key, v] of Object.entries(props || {})) {
            if (v == null || v === false) continue;
            if (key === 'class') el.className = v;
            else if (key === 'value') value = v;
            else if (key.startsWith('on')) el.addEventListener(key.slice(2), v);
            else el.setAttribute(key, v === true ? '' : String(v));
        }
        add(el, kids);
        if (value !== undefined) el.value = value;
        return el;
    }

    function s(tag, props, ...kids) {
        const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
        for (const [key, v] of Object.entries(props || {})) {
            if (v != null && v !== false) el.setAttribute(key, String(v));
        }
        add(el, kids);
        return el;
    }

    function api(path, body) {
        const options = { credentials: 'same-origin', headers: { 'X-GW-Admin': '1' } };
        if (body !== undefined) {
            options.method = 'POST';
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        return fetch(path, options).then(
            (response) => response.json().catch(() => ({})).then((data) => {
                if (!response.ok) {
                    const detail = typeof data.detail === 'string' ? data.detail
                        : 'That did not work (' + response.status + '). Check what you typed and try again.';
                    throw Object.assign(new Error(detail), { status: response.status });
                }
                return data;
            }),
            () => { throw new Error('Cannot reach GoWild Scanner. Is its server running?'); });
    }

    const n = (x) => Number(x || 0).toLocaleString('en-US');
    const money = (cents) => (cents / 100).toLocaleString('en-US', { style: 'currency', currency: 'USD' });
    const plural = (count, word) => n(count) + ' ' + word + (Number(count) === 1 ? '' : 's');

    function span(minutes) {
        if (minutes == null) return '';
        const m = Math.round(minutes);
        if (m < 1) return 'under a minute';
        if (m < 60) return m + ' min';
        const hours = Math.floor(m / 60);
        if (hours < 48) return hours + ' h' + (m % 60 ? ' ' + (m % 60) + ' min' : '');
        return Math.round(m / 1440) + ' days';
    }
    const ago = (minutes) => (minutes == null ? 'never' : minutes < 1 ? 'just now' : span(minutes) + ' ago');
    const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    const dateTime = (iso) => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    // "2026-12-13T21" (an hour on the server's UTC clock) as this device's day and hour.
    const hourLabel = (stamp) => new Date(stamp + ':00:00Z').toLocaleString([], { weekday: 'short', hour: 'numeric' });

    function dayLabel(ymd, withWeekday) {
        const [y, m, d] = ymd.split('-').map(Number);
        return new Date(y, m - 1, d).toLocaleDateString('en-US',
            withWeekday ? { weekday: 'short', month: 'short', day: 'numeric' } : { month: 'short', day: 'numeric' });
    }

    function localDay() {
        const d = new Date();
        return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    }

    const ICONS = {
        good: 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm-1.2 14.2-4-4 1.4-1.4 2.6 2.6 5.4-5.4 1.4 1.4z',
        warning: 'M12 2 1 21h22zm-1 7h2v6h-2zm0 8h2v2h-2z',
        serious: 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zM8.5 8H11v8H8.5zM13 8h2.5v8H13z',
        critical: 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm4.2 12.8-1.4 1.4-2.8-2.8-2.8 2.8-1.4-1.4 2.8-2.8-2.8-2.8 1.4-1.4 2.8 2.8 2.8-2.8 1.4 1.4-2.8 2.8z',
        off: 'M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm0 3a7 7 0 1 1 0 14 7 7 0 0 1 0-14z',
    };
    const icon = (level) => s('svg', { viewBox: '0 0 24 24', class: 'ico-' + level, 'aria-hidden': 'true' },
        s('path', { d: ICONS[level], fill: 'currentColor', 'fill-rule': 'evenodd' }));
    const pill = (level, label) => h('span', { class: 'pill' }, icon(level), label);

    const card = (title, ...kids) => h('section', { class: 'card' }, title ? h('h2', null, title) : null, kids);
    const tile = (label, value, sub) => h('div', { class: 'tile' },
        h('div', { class: 'tile-label' }, label), h('div', { class: 'tile-value' }, value),
        sub ? h('div', { class: 'tile-sub' }, sub) : null);
    const link = (href, text) => h('a', { href }, text);

    function meter(part, whole) {
        const fill = h('div', { class: 'meter-fill' });
        fill.style.width = (whole ? Math.round((100 * part) / whole) : 0) + '%';
        return h('div', { class: 'meter', role: 'img', 'aria-label': n(part) + ' of ' + n(whole) }, fill);
    }

    function table(heads, rows) {
        const cls = (i) => (Array.isArray(heads[i]) ? heads[i][1] : null);
        const label = (i) => (Array.isArray(heads[i]) ? heads[i][0] : heads[i]);
        return h('div', { class: 'table-wrap' }, h('table', null,
            h('thead', null, h('tr', null, heads.map((_, i) => h('th', { class: cls(i), scope: 'col' }, label(i))))),
            h('tbody', null, rows.map((cells) => h('tr', null, cells.map((cell, i) => h('td', { class: cls(i) }, cell)))))));
    }

    function fold(id, title, body, openAtFirst) {
        const el = h('details', { open: id in folds ? folds[id] : !!openAtFirst }, h('summary', null, title), body);
        el.addEventListener('toggle', () => { folds[id] = el.open; });
        return el;
    }

    function toast(text) {
        document.querySelectorAll('.toast').forEach((old) => old.remove());
        const el = h('div', { class: 'toast', role: 'status' }, text);
        document.body.appendChild(el);
        setTimeout(() => el.remove(), 2600);
    }

    function say(el, text, kind) {
        el.textContent = text || '';
        el.className = 'msg ' + (kind || '');
    }

    /** Run a save: lock the button, show what went wrong, otherwise carry on. */
    function submit(button, messageEl, work) {
        button.disabled = true;
        say(messageEl, '');
        return work().catch((error) => say(messageEl, error.message, 'bad')).then(() => { button.disabled = false; });
    }

    // ── charts ───────────────────────────────────────────────────────────

    function niceTop(max) {
        if (max <= 2) return 2;
        const pow = max < 10 ? 1 : Math.pow(10, Math.floor(Math.log10(max)));
        return [1, 2, 4, 6, 8, 10].map((k) => k * pow).find((v) => v >= max);
    }

    const roundedTop = (x, y, w, height, r) =>
        `M${x},${y + height}V${y + r}a${r},${r} 0 0 1 ${r},${-r}h${w - 2 * r}a${r},${r} 0 0 1 ${r},${r}V${y + height}z`;

    /** Lookups per day as bars. One series, so no legend; hover or tap a bar for the day. */
    function drawDays(box, days) {
        box.textContent = '';
        const max = Math.max(...days.map((d) => d.lookups));
        if (!max) {
            box.appendChild(h('p', { class: 'empty' }, 'No lookups in the last 14 days yet.'));
            return;
        }
        const W = Math.max(260, box.clientWidth || 600);
        const H = 190, left = 36, right = 6, topPad = 20, bottom = 24;
        const plotW = W - left - right, plotH = H - topPad - bottom;
        const top = niceTop(max);
        const step = plotW / days.length;
        const barW = Math.max(4, Math.min(30, step - Math.max(2, step * 0.3)));
        const every = step >= 46 ? 1 : step >= 23 ? 2 : 3;
        const yOf = (v) => topPad + plotH - (v / top) * plotH;
        const svg = s('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img',
                               'aria-label': 'Lookups per day, last 14 days' });
        [top, top / 2, 0].forEach((v) => {
            svg.appendChild(s('line', { x1: left, x2: W - right, y1: yOf(v), y2: yOf(v), class: v ? 'grid' : 'base' }));
            svg.appendChild(s('text', { x: left - 6, y: yOf(v) + 4, 'text-anchor': 'end' }, n(v)));
        });
        const tip = h('div', { class: 'tip', hidden: true });
        const peak = days.map((d) => d.lookups).lastIndexOf(max);
        days.forEach((d, i) => {
            const x = left + i * step + (step - barW) / 2;
            const height = d.lookups ? Math.max(2, (d.lookups / top) * plotH) : 0;
            const y = topPad + plotH - height;
            const hit = s('rect', { x: left + i * step, y: topPad, width: step, height: plotH, class: 'hit' });
            const show = () => {
                tip.textContent = '';
                add(tip, [h('b', null, dayLabel(d.day, true)), plural(d.lookups, 'lookup') + ' · ' + plural(d.people, 'person').replace('persons', 'people')]);
                tip.style.left = Math.max(70, Math.min(W - 70, x + barW / 2)) + 'px';
                tip.style.top = Math.max(34, y - 6) + 'px';
                tip.hidden = false;
            };
            hit.addEventListener('mouseenter', show);
            hit.addEventListener('click', show);
            hit.addEventListener('mouseleave', () => { tip.hidden = true; });
            svg.appendChild(hit);
            if (height) {
                svg.appendChild(s('path', { d: roundedTop(x, y, barW, height, Math.min(4, barW / 2, height)), class: 'bar' }));
            }
            if (d.lookups && (i === peak || i === days.length - 1)) {  // label only the peak and today
                svg.appendChild(s('text', { x: x + barW / 2, y: y - 5, 'text-anchor': 'middle', class: 'val' }, n(d.lookups)));
            }
            if ((days.length - 1 - i) % every === 0) {
                svg.appendChild(s('text', { x: x + barW / 2, y: H - 6, 'text-anchor': 'middle' }, dayLabel(d.day)));
            }
        });
        add(box, [svg, tip]);
    }

    function daysChart(days) {
        const box = h('div', { class: 'chart' });
        redraws.push(() => drawDays(box, days));
        return box;
    }

    function cityBars(rows) {
        if (!rows.length) return h('p', { class: 'empty' }, 'No lookups in the last 7 days yet.');
        const max = rows[0].lookups;
        const box = h('div', { class: 'hbars' });
        rows.forEach((row) => {
            const fill = h('div', { class: 'hbar-fill' });
            fill.style.width = Math.max(1, Math.round((100 * row.lookups) / max)) + '%';
            add(box, [
                h('div', { class: 'name' }, h('b', null, row.origin), ' ', CITY[row.origin] || ''),
                h('div', { class: 'hbar' }, fill),
                h('div', { class: 'num' }, n(row.lookups)),
            ]);
        });
        return box;
    }

    // ── what the scanner is doing, in words ──────────────────────────────

    function scannerStatus(sc) {
        const seen = sc.worker.seconds_ago;
        const programDown = seen == null || seen > 600;
        if (!sc.enabled) {
            return { level: 'off', label: 'Off',
                     text: 'The scanner is switched off. Nothing is checking Frontier, so the app only has what was found earlier.' };
        }
        const helper = (sc.backups || []).find((b) => b.searching && b.seconds_ago != null && b.seconds_ago <= 600);
        if (programDown && helper) {
            return { level: 'warning', label: 'Backup at work',
                     text: helper.name + ' is doing the searches. The scanner program on the PC ' +
                           (seen == null ? 'has not checked in yet.' : 'last checked in ' + ago(seen / 60) + '.') };
        }
        if (programDown) {
            return { level: 'critical', label: 'Not running',
                     text: 'The scanner is switched on, but the scanner program on the PC ' +
                           (seen == null ? 'has not checked in yet.' : 'last checked in ' + ago(seen / 60) + '.') +
                           ' Make sure GoWild Scanner is running on the PC.' };
        }
        if (sc.pause.paused) {
            return sc.pause.kind === 'blocked'
                ? { level: 'serious', label: 'Paused',
                    text: "Frontier's site refused a search (its bot check). The scanner stopped and will try again at " + clock(sc.pause.until) + '.' }
                : { level: 'warning', label: 'Paused',
                    text: 'Searches kept failing, so the scanner is waiting until ' + clock(sc.pause.until) + ' before trying again.' };
        }
        if (!sc.markets.count) {
            return { level: 'warning', label: 'Starting', text: "Getting Frontier's list of routes before the first search." };
        }
        if (!sc.hour.searches) {
            return { level: 'good', label: 'On', text: 'Switched on. No searches have finished in the last hour yet.' };
        }
        const trouble = sc.hour.blocked + sc.hour.errors;
        return { level: 'good', label: 'Running',
                 text: plural(sc.hour.searches, 'search').replace('searchs', 'searches') + ' in the last hour, ' +
                       plural(sc.hour.flights, 'GoWild flight') + ' found' +
                       (trouble ? ', ' + n(trouble) + ' did not work' : '') + '.' };
    }

    // The public site is a separate copy that the PC keeps up to date. Nothing to show until
    // one has been fed from here at least once.
    function publicCopyStatus(pc) {
        const seen = pc ? pc.seconds_ago : null;
        if (seen == null) return null;
        if (seen <= 180) {
            return { level: 'good', label: 'Up to date',
                     text: 'The public site got the latest flight list ' + ago(seen / 60) + '.' };
        }
        const text = 'The public site last got the flight list ' + ago(seen / 60) +
                     '. The PC carries it there, so make sure GoWild Scanner is running on the PC.';
        return seen <= 900 ? { level: 'warning', label: 'Behind', text: text }
                           : { level: 'critical', label: 'Not updating', text: text };
    }

    const statusRow = (status) => h('div', { class: 'status-row' },
        pill(status.level, status.label), h('p', { class: 'sub' }, status.text));

    // ── pages ────────────────────────────────────────────────────────────

    function pageOverview() {
        const u = state.usage, sc = state.scanner, d = state.donations;
        const status = scannerStatus(sc);
        const publicCopy = publicCopyStatus(state.public_copy);
        const todo = [];
        if (publicCopy && publicCopy.level !== 'good') {
            todo.push([publicCopy.level, [publicCopy.text]]);
        }
        if (!state.settings.donate_url) {
            todo.push(['warning', ['No donation link yet, so the support pop-up stays hidden in the app. ',
                                   link('#donations', 'Add your link')]]);
        }
        if (!sc.enabled) {
            todo.push(['off', ['The scanner is off. ', link('#scanner', 'Open the scanner page'), ' to switch it on.']]);
        } else if (status.level !== 'good') {
            todo.push([status.level, [status.text + ' ', link('#scanner', 'Open the scanner page')]]);
        }
        const showing = sc.flights_shown.today + sc.flights_shown.tomorrow;
        return [
            h('div', { class: 'tiles' },
                tile('Lookups today', n(u.today.lookups), n(u.week.lookups) + ' in the last 7 days'),
                tile('People today', n(u.today.people), n(u.week.people) + ' in the last 7 days'),
                tile('Flights in the app now', n(showing),
                     n(sc.flights_shown.today) + ' today, ' + n(sc.flights_shown.tomorrow) + ' tomorrow'),
                tile('Donations, last 30 days', money(d.month_cents), plural(d.month_count, 'donation') + ' recorded')),
            card('Scanner', statusRow(status)),
            publicCopy ? card('Public site', statusRow(publicCopy)) : null,
            todo.length ? card('Worth a look', h('ul', { class: 'todo' },
                todo.map(([level, body]) => h('li', null, icon(level), h('span', null, body))))) : null,
            card('Lookups per day', h('p', { class: 'sub' }, 'Last 14 days. A lookup is one time someone asked the app for flights.'),
                 daysChart(u.days)),
            card('Recent activity', state.activity.length
                ? table(['When', 'What happened'], state.activity.slice(0, 12).map((row) => [
                    h('span', { class: 'soft' }, dateTime(row.at)), row.detail]))
                : h('p', { class: 'empty' }, 'Nothing yet.')),
        ];
    }

    function switchCard(sc, status) {
        const state_ = h('div', { class: 'switch-state' }, sc.enabled ? 'Scanner is on' : 'Scanner is off');
        const message = h('span', { class: 'msg' });
        const flip = (value, button) => submit(button, message, () =>
            api('/api/admin/settings', { scanner_enabled: value }).then(() => {
                confirming = false;
                toast(value ? 'Scanner switched on' : 'Scanner switched off');
                return refresh(true);
            }));
        const turnOn = h('button', { class: 'btn', type: 'button', onclick: (e) => flip(true, e.currentTarget) }, 'Turn it on');
        const box = h('div', { class: 'confirm', hidden: true },
            h('h3', null, 'Turn the scanner on?'),
            h('p', null, "This PC will search Frontier's website for GoWild seats around the clock, through your own internet connection."),
            h('p', null, "Frontier's site has a bot check. When it refuses a search, the scanner stops and waits (10 minutes, then longer each time) instead of pushing on. Frontier could still limit or block your connection for a while, and that would also affect booking flights from the same connection."),
            h('div', { class: 'actions' }, turnOn,
              h('button', { class: 'btn plain', type: 'button', onclick: () => { confirming = false; box.hidden = true; } }, 'Leave it off')));
        const toggle = h('button', {
            class: 'switch', type: 'button', role: 'switch', 'aria-checked': String(sc.enabled),
            'aria-label': 'Scanner',
            onclick: (e) => {
                if (sc.enabled) { flip(false, e.currentTarget); return; }
                confirming = true;
                box.hidden = false;
                turnOn.focus();
            },
        });
        return card(null,
            h('div', { class: 'switch-row' }, toggle, h('div', null, state_, h('p', { class: 'sub' }, status.text)), message),
            box);
    }

    function pauseBanner(sc) {
        if (!sc.enabled || !sc.pause.paused) return null;
        const blocked = sc.pause.kind === 'blocked';
        const message = h('span', { class: 'msg' });
        const button = h('button', { class: 'btn plain small', type: 'button', onclick: (e) =>
            submit(e.currentTarget, message, () => api('/api/admin/scanner/resume', {}).then(() => {
                toast('Pause cleared');
                return refresh(true);
            })) }, 'Try again now');
        return h('div', { class: 'banner ' + (blocked ? '' : 'is-warning') },
            h('span', null, blocked
                ? 'Paused until ' + clock(sc.pause.until) + ". Frontier's site refused a search. Trying again sooner makes a longer block more likely, so waiting is the safer choice."
                : 'Paused until ' + clock(sc.pause.until) + ' because searches kept failing.'),
            button, message);
    }

    function tierCard(title, t, emptyText, about) {
        if (!t.searches) {
            return h('section', { class: 'card tier' }, h('h3', null, title), h('p', { class: 'sub' }, emptyText));
        }
        const notes = [];
        if (t.never) notes.push(n(t.never) + ' not checked yet');
        if (t.oldest_minutes != null) notes.push('oldest check ' + ago(t.oldest_minutes));
        return h('section', { class: 'card tier' },
            h('h3', null, title),
            h('div', { class: 'big' }, n(t.on_time),
              h('small', null, ' of ' + n(t.searches) + ' checked in the last ' + span(t.target_minutes))),
            meter(t.on_time, t.searches),
            h('div', { class: 'meter-line' },
              h('span', null, (about ? about + ' · ' : '') + plural(t.routes, 'route') + ' × today and tomorrow'),
              h('span', null, notes.join(' · '))));
    }

    function numberField(key, label, unit, hint) {
        const input = h('input', { type: 'number', id: 'f-' + key, inputmode: 'numeric', step: 1, required: true,
                                   min: LIMITS[key][0], max: LIMITS[key][1], value: state.settings[key] });
        return {
            key,
            read: () => Number(input.value),
            el: h('div', { class: 'field' },
                h('label', { for: 'f-' + key }, label),
                h('div', { class: 'with-unit' }, input, unit ? h('span', null, unit) : null),
                hint ? h('div', { class: 'hint' }, hint) : null),
        };
    }

    function settingsForm(parts, extra, buttonText) {
        const message = h('span', { class: 'msg' });
        const button = h('button', { class: 'btn', type: 'submit' }, buttonText || 'Save');
        return h('form', {
            novalidate: true,
            onsubmit: (e) => {
                e.preventDefault();
                const body = {};
                for (const part of parts) body[part.key] = part.read();
                submit(button, message, () => api('/api/admin/settings', body).then(() => {
                    dirty = false;
                    toast('Saved');
                    return refresh(true);
                }));
            },
        }, h('div', { class: 'form' }, parts.map((part) => part.el)), extra || null,
           h('div', { class: 'actions' }, button, message));
    }

    // The backups: small computers somewhere else that carry on when this end goes dark.
    function backupCard(backups) {
        if (!backups || !backups.length) return null;
        const searches = (count) => n(count) + (count === 1 ? ' search' : ' searches');
        const status = (b) => {
            const seen = b.seconds_ago;
            if (seen == null) {
                return { level: 'warning', label: 'Not heard yet', text: 'It has a place in line but has not checked in yet.' };
            }
            if (seen > 1200) {
                return { level: 'critical', label: 'Not answering',
                         text: 'Last checked in ' + ago(seen / 60) + '. Make sure it has power and internet.' };
            }
            if (b.feeding) {
                return { level: 'warning', label: 'Covering',
                         text: 'Feeding the public site' + (b.searching ? ' and searching' : '') + ' since ' +
                               clock(b.cover.from) + ': ' + searches(b.cover.searches) + ' so far.' };
            }
            if (b.browser === false) {
                return { level: 'serious', label: 'Needs a look',
                         text: 'It checks in, but its browser does not start, so it could not search.' };
            }
            return { level: 'good', label: 'Ready',
                     text: 'Checked in ' + ago(seen / 60) + '. It steps in when this end has been quiet for ' +
                           n(b.quiet_minutes) + ' minutes.' };
        };
        return card('Backup',
            backups.map((b) => [
                h('p', null, h('b', null, b.name), backups.length > 1 ? ' · number ' + n(b.place) + ' in line' : ''),
                statusRow(status(b)),
                b.cover && b.cover.to ? h('p', { class: 'note' }, 'Last covered from ' + dateTime(b.cover.from) + ' to ' +
                    dateTime(b.cover.to) + ', ' + searches(b.cover.searches) + '.') : null]),
            h('p', { class: 'note' }, 'A backup is on another internet line. It follows this switch, this hourly limit ' +
              'and any pause, and only one place works at a time.'));
    }

    // What the landing page's score card is showing, or would show.
    function scoreCard(score, maxAge) {
        if (!score || !(score.days || []).length) return null;
        const what = score.fare ? 'available for $' + score.fare : 'with a GoWild seat';
        const most = (d) => (d.cities || []).filter(c => c.seats > 0).slice(0, 6)
            .map(c => (c.name || c.origin) + ' ' + n(c.seats) + ' of ' + n(c.flights)).join(', ');
        const where = score.days.map((d, i) => most(d) ? (i ? 'Tomorrow: ' : 'Today: ') + most(d) + '.' : '')
            .filter(Boolean).join(' ');
        return card('Score card',
            h('div', { class: 'tiles' }, score.days.map((d, i) =>
                tile(i ? 'Tomorrow' : 'Today', [n(d.seats), h('small', null, ' of ' + n(d.flights))],
                     d.flights ? 'direct flights ' + what + ', on ' + plural(d.routes, 'route')
                               : 'no direct flights checked yet'))),
            where ? h('p', { class: 'note' }, 'Most seats by departure city. ' + where) : null,
            h('p', { class: 'note' }, 'Direct flights checked in the last ' + span(maxAge) +
              ' that have not left yet, with or without a GoWild seat. The landing page shows a day once it has at least ' +
              n(score.min_flights) + ' of them.'));
    }

    function pageScanner() {
        const sc = state.scanner, set = state.settings;
        const status = scannerStatus(sc);
        const tiers = sc.tiers;
        const measured = sc.per_minute;
        const limit = set.searches_per_hour;           // 0 = no speed limit
        const speed = limit ? Math.min(measured || limit / 60, limit / 60) : measured || set.tabs * 6;
        const late = 2 * set.all_minutes;             // "every 30 to 60 minutes"
        const pace = span(set.all_minutes) + ' to ' + span(late);
        const popularLoad = set.popular_minutes ? tiers.popular.searches / set.popular_minutes : 0;
        const leftForRest = Math.max(speed - popularLoad, 0.4 * speed);
        const background = leftForRest - (set.all_minutes ? tiers.wanted.searches / set.all_minutes : 0);
        const pass = measured ? sc.sweep_minutes : background > 0 ? tiers.all.searches / background : null;
        const perCity = sc.cities.length ? (tiers.wanted.searches + tiers.all.searches) / sc.cities.length : 0;
        const canHold = perCity ? Math.floor(leftForRest * late / perCity) : 0;
        const looking = sc.looking || [];
        const keepsUp = speed >= sc.needed_per_minute;
        const counts = sc.scope_routes || {};
        const direct = sc.direct || { on: false };
        const finding = direct.on && direct.due > 0;    // one search in so many goes to finding out
        const useful = limit ? limit * (finding ? 1 - 1 / direct.every : 1) : 0;   // searches an hour left for the rest
        // With a limit every route gets its turn, and a popular one three turns.
        const others = tiers.wanted.searches + tiers.all.searches;
        const lap = useful ? (3 * tiers.popular.searches + others) / (useful / 60) : 0;    // minutes
        const directBox = h('input', { type: 'checkbox', id: 'f-direct_only', checked: !!set.direct_only });

        const scopeName = 'f-scope';
        const scopeOption = (value, label, hint) => h('label', { class: 'check' },
            h('input', { type: 'radio', name: scopeName, value, checked: set.scope === value }),
            h('span', null, label, hint ? h('span', { class: 'hint' }, ' ' + hint) : null));
        const scopeBox = h('div', { class: 'radio' },
            scopeOption('top', 'The 16 popular cities in the app', counts.top ? '(' + plural(counts.top, 'route') + ')' : ''),
            scopeOption('app', 'Every city in the app', counts.app ? '(' + plural(counts.app, 'route') + ')' : ''),
            scopeOption('network', "Frontier's whole network", counts.network ? '(' + plural(counts.network, 'route') + ')' : ''));
        const parts = [
            numberField('popular_minutes', 'Check popular routes every', 'minutes'),
            numberField('all_minutes', 'Check a city people are looking at every', 'minutes',
                        'When someone looks up a city in the app, its other routes go to the front of the line for the next hour. With many cities being looked at at once this can stretch to twice as long. Everything else is checked in the background.'),
            numberField('popular_routes', 'Routes treated as popular', 'routes',
                        'Chosen for you: the cities people look up most and the routes that most often have GoWild seats.'),
            numberField('tabs', 'Searches running at once', 'at a time',
                        "More is faster, but makes it more likely that Frontier's site starts refusing searches."),
            numberField('searches_per_hour', "Search Frontier's site at most", 'times an hour',
                        'Use 0 for no limit. With a limit the scanner does one search at a time, evenly spaced. A city with nothing to show goes first, then every route gets its turn: popular ones come round three times as often. In the evening tomorrow goes before today.'),
            numberField('max_age_minutes', 'Stop showing a flight after', 'minutes without a fresh check',
                        'The app shows when each flight was last checked. Older ones than this are hidden.'),
            numberField('max_fare', 'Only show flights that cost', 'dollars or less',
                        'At 16, only nonstop flights show: a GoWild seat on a nonstop costs about $15, and one with a layover costs more because each leg adds its own taxes. Flights abroad also cost more. Use 0 to show every GoWild flight.'),
            { key: 'scope', read: () => (scopeBox.querySelector('input:checked') || {}).value || set.scope,
              el: h('div', { class: 'field full' }, h('div', { class: 'label' }, 'Which routes to cover'), scopeBox,
                    h('div', { class: 'hint' }, 'Fewer routes means each one is checked more often.')) },
            { key: 'direct_only', read: () => directBox.checked,
              el: h('div', { class: 'field full' },
                    h('label', { class: 'check' }, directBox, h('span', null, 'Only search routes that fly nonstop')),
                    h('div', { class: 'hint' }, "A GoWild seat on a trip with a layover never costs $16, so searching for one is wasted. Frontier's route list does not say which routes fly nonstop, so the scanner finds out as it goes: one search in " +
                        n(direct.every || 4) + ' goes to a route it has not looked at yet. Switched off, every route above is searched.')) },
        ];

        const explain = (limit ? 'The speed limit comes first: at most ' + n(limit) + (limit === 1 ? ' search' : ' searches') +
            ' an hour. The times that follow are targets, met only as far as the limit allows. ' : '') +
            (direct.on ? 'Only routes seen flying nonstop are searched. ' : '') +
            'Popular routes are checked every ' + span(set.popular_minutes) +
            ". When someone looks up a city in the app, the rest of that city's routes go to the front of the line and are checked again every " +
            pace + ' for the next hour. Everything else is checked in the background, longest wait first. ' +
            "The app shows people how long ago each flight was checked and points them to Frontier's site for anything newer.";
        const behind = speed < popularLoad
            ? h('div', { class: 'banner is-warning gap' }, h('span', null,
                (limit ? 'At this limit' : 'At this speed') + ' the popular routes cannot all be checked every ' + span(set.popular_minutes) +
                (limit ? '. They still go first, most overdue first.'
                       : '. They still go first. Treat fewer routes as popular, or check them less often.')))
            : !keepsUp
            ? h('div', { class: 'banner is-warning gap' }, h('span', null,
                'More cities are being looked at right now than one connection can keep at this pace, so their checks are running past ' +
                span(late) + '.'))
            : null;
        const tooOld = pass != null && pass > set.max_age_minutes
            ? h('div', { class: 'banner is-info gap' }, h('span', null,
                'One lap of the background routes (about ' + span(pass) + ') takes longer than flights stay in the app (' + span(set.max_age_minutes) +
                '), so a city nobody has opened for a while can show nothing at first. It is checked within minutes of someone opening it. Covering fewer routes shortens the lap.'))
            : null;

        return [
            switchCard(sc, status),
            pauseBanner(sc),
            h('div', { class: 'two' },
                tierCard('Popular routes · every ' + span(set.popular_minutes), tiers.popular,
                         'None. Set "Routes treated as popular" above zero to use this.'),
                tierCard('Cities people are looking at · every ' + pace, tiers.wanted,
                         looking.length ? 'The cities being looked at have no other routes to check.'
                                        : 'Nobody has looked up a city in the last hour.',
                         looking.map((c) => c.origin).join(', ')),
                tierCard((direct.on ? 'Other nonstop routes' : 'Everything else') + ' · in the background', tiers.all,
                         direct.on && !direct.known ? 'No nonstop routes are known yet. The scanner is finding them.' : 'Nothing else to check.')),
            card('Can it keep up?',
                h('div', { class: 'tiles' },
                    limit
                        ? tile('Speed', [n(limit), h('small', null, ' an hour')],
                               'the limit set below: one search about every ' + span(60 / limit))
                        : tile('Speed', [measured ? (Math.round(measured * 10) / 10) : 'about ' + n(speed), h('small', null, ' a minute')],
                               measured ? 'searches, measured over the last hour' : 'estimate: about 6 searches a minute for each one running'),
                    limit ? [
                        tile('Each popular route', tiers.popular.searches
                                 ? 'about every ' + span(lap / 3)
                                 : direct.on ? 'none known yet' : 'none set',
                             finding ? 'at this limit, with one search in ' + n(direct.every) + ' going to finding nonstop routes'
                                     : 'how often it is checked at this limit'),
                        tile('Every other route', others ? 'about every ' + span(lap) : 'none',
                             lap > set.max_age_minutes ? 'slower than flights stay in the app (' + span(set.max_age_minutes) + '), so some cities look empty'
                                                       : 'fast enough to keep every city filled'),
                    ] : [
                        tile('Popular routes use', [n(Math.ceil(popularLoad)), h('small', null, ' a minute')],
                             'leaves about ' + n(Math.floor(leftForRest)) + ' a minute for everything else'),
                        tile('Cities it can keep at ' + pace, 'about ' + n(canHold),
                             looking.length === 1 ? '1 is being looked at now' : n(looking.length) + ' are being looked at now'),
                        tile('One lap of everything else', pass == null ? 'on hold' : 'about ' + span(pass),
                             pass == null ? 'the cities being looked at are using the whole scanner' : 'the cities nobody is looking at'),
                    ]),
                h('p', { class: 'sub gap' }, explain),
                behind,
                tooOld,
                h('p', { class: 'note' }, "More computers on the same internet connection would not make this faster. The PC is not the limit: Frontier's site is, and it sees one connection.")),
            direct.on ? card('Nonstop routes',
                h('div', { class: 'tiles' },
                    tile('Fly nonstop', n(direct.known), 'routes the scanner keeps checking'),
                    tile('Not looked at yet', n(direct.unknown), direct.unknown ? 'one look each, the biggest routes first' : 'every route has had a look'),
                    tile('No nonstop found', n(direct.none), 'looked at again from time to time')),
                h('p', { class: 'sub gap' }, "Frontier's route list names " + plural(direct.routes, 'route') +
                  ' for these cities, most of them only with a change of planes, and does not say which fly nonstop. ' +
                  'The scanner learns it from what the searches show: a nonstop flight listed for the route, or a one-stop trip, which is two nonstop flights. ' +
                  'So most searches teach it several routes at once.'),
                h('p', { class: 'note' }, 'A route counts as nonstop for ' + n(direct.days) +
                  ' days after a nonstop flight was last seen on it. To search every route again, untick "Only search routes that fly nonstop" below.')) : null,
            scoreCard(sc.score, set.max_age_minutes),
            backupCard(sc.backups),
            card('Pace', h('p', { class: 'sub' }, 'Changes take effect on the next round of searches.'),
                 settingsForm(parts, null, 'Save pace')),
            card('Departure cities',
                h('p', { class: 'sub' },
                  sc.markets.count
                      ? 'Route list from Frontier: ' + plural(sc.markets.count, 'route') + ', updated ' +
                        (sc.markets.updated_at ? dateTime(sc.markets.updated_at) : 'never') + '.'
                      : "Frontier's route list has not been fetched yet, so these are every pair of app cities."),
                fold('cities', 'Show every city (' + sc.cities.length + ')', table(
                    ['City', ['Routes', 'num hide-s'], 'Checked in the last ' + span(late), 'Last check',
                     [dayLabel(sc.dates[0]), 'num'], [dayLabel(sc.dates[1]), 'num']],
                    sc.cities.map((c) => [
                        [h('span', { class: 'code' }, c.origin), h('span', { class: 'soft hide-s' }, ' ' + (CITY[c.origin] || '')),
                         c.looking ? [' ', h('span', { class: 'chip' }, 'looking now')] : null],
                        n(c.routes),
                        h('div', { class: 'wide' }, meter(c.on_time, c.searches),
                          h('div', { class: 'soft' }, n(c.on_time) + ' of ' + n(c.searches))),
                        h('span', { class: 'nowrap' }, c.newest_minutes == null ? 'not yet' : ago(c.newest_minutes)),
                        n(c.flights_today), n(c.flights_tomorrow),
                    ])), false),
                h('p', { class: 'note' }, 'The last two columns are GoWild flights showing in the app for each day.')),
            card('Popular routes right now',
                sc.popular.length
                    ? h('div', { class: 'chips' }, sc.popular.map((route) => h('span', { class: 'chip' }, route.replace('-', ' → '))))
                    : h('p', { class: 'empty' }, 'None. Set "Routes treated as popular" above zero to use this.')),
            card('Hour by hour, last 24 hours', (sc.hours || []).length
                ? table(['Hour', ['Searches', 'num'], ['Worked', 'num'], ['Refused', 'num'], ['Failed', 'num'], ['Flights', 'num']],
                        sc.hours.map((x) => [h('span', { class: 'nowrap' }, hourLabel(x.hour)), n(x.searches), n(x.ok),
                                             n(x.blocked), n(x.errors), n(x.flights)]))
                : h('p', { class: 'empty' }, 'No searches in the last 24 hours.'),
                h('p', { class: 'note' }, 'Worked: Frontier\'s site answered the search. Failed: it gave no flight data. Refused: it showed its bot check.')),
            card('Latest rounds', sc.batches.length
                ? table(['When', ['Searches', 'num'], ['Worked', 'num'], ['Refused', 'num'], ['Failed', 'num'],
                         ['Flights', 'num'], ['Took', 'num hide-s']],
                        sc.batches.map((b) => [h('span', { class: 'nowrap' }, dateTime(b.at)), n(b.searches), n(b.ok),
                                               n(b.blocked), n(b.errors), n(b.flights),
                                               b.seconds ? Math.round(b.seconds) + ' s' : '']))
                : h('p', { class: 'empty' }, 'No searches yet.'),
                h('p', { class: 'note' }, 'Scanner program: ' +
                  (sc.worker.seconds_ago == null ? 'has not checked in.'
                      : (sc.worker.id || 'unknown') + ', checked in ' + ago(sc.worker.seconds_ago / 60) + '.'))),
        ];
    }

    function pageDonations() {
        const d = state.donations, set = state.settings, ev = state.usage.prompt_30d;
        const urlInput = h('input', { type: 'url', id: 'f-donate_url', inputmode: 'url', autocomplete: 'off',
                                      placeholder: 'https://', value: set.donate_url || '' });
        const promptBox = h('input', { type: 'checkbox', id: 'f-donate_prompt', checked: !!set.donate_prompt });
        const parts = [
            { key: 'donate_url', read: () => urlInput.value.trim(),
              el: h('div', { class: 'field full' }, h('label', { for: 'f-donate_url' }, 'Your donation link'), urlInput,
                    h('div', { class: 'hint' }, 'Where people go to give: for example your PayPal.Me, Venmo, Cash App, Buy Me a Coffee or Stripe payment link. It must start with https://')) },
            numberField('donate_amount', 'Suggested amount', 'dollars'),
            { key: 'donate_prompt', read: () => promptBox.checked,
              el: h('div', { class: 'field' }, h('div', { class: 'label' }, 'Pop-up'),
                    h('label', { class: 'check' }, promptBox, h('span', null, 'Show the support pop-up in the app')),
                    h('div', { class: 'hint' }, "It appears after a person's 4th lookup, then their 10th, 20th, 30th and so on.")) },
        ];

        const amount = h('input', { type: 'number', id: 'd-amount', inputmode: 'decimal', step: '0.01', min: '0.01',
                                    required: true, value: set.donate_amount });
        const day = h('input', { type: 'date', id: 'd-day', value: localDay() });
        const name = h('input', { type: 'text', id: 'd-name', maxlength: 80, autocomplete: 'off' });
        const method = h('input', { type: 'text', id: 'd-method', maxlength: 40, list: 'd-methods', autocomplete: 'off' });
        const note = h('input', { type: 'text', id: 'd-note', maxlength: 200, autocomplete: 'off' });
        const addMessage = h('span', { class: 'msg' });
        const addButton = h('button', { class: 'btn', type: 'submit' }, 'Record donation');
        const addForm = h('form', {
            novalidate: true,
            onsubmit: (e) => {
                e.preventDefault();
                submit(addButton, addMessage, () => api('/api/admin/donations', {
                    amount: amount.value, day: day.value, name: name.value, method: method.value, note: note.value,
                }).then(() => { dirty = false; toast('Donation recorded'); return refresh(true); }));
            },
        }, h('div', { class: 'form' },
               h('div', { class: 'field' }, h('label', { for: 'd-amount' }, 'Amount'),
                 h('div', { class: 'with-unit' }, h('span', null, '$'), amount)),
               h('div', { class: 'field' }, h('label', { for: 'd-day' }, 'Date'), day),
               h('div', { class: 'field' }, h('label', { for: 'd-name' }, 'From (optional)'), name),
               h('div', { class: 'field' }, h('label', { for: 'd-method' }, 'How (optional)'), method,
                 h('datalist', { id: 'd-methods' },
                   ['PayPal', 'Venmo', 'Cash App', 'Zelle', 'Card', 'Cash'].map((m) => h('option', { value: m })))),
               h('div', { class: 'field full' }, h('label', { for: 'd-note' }, 'Note (optional)'), note)),
           h('div', { class: 'actions' }, addButton, addMessage));

        const removeButton = (row) => {
            let armed = false;
            return h('button', { class: 'btn danger small', type: 'button', onclick: (e) => {
                const button = e.currentTarget;
                if (!armed) {
                    armed = true;
                    button.textContent = 'Really remove?';
                    setTimeout(() => { armed = false; button.textContent = 'Remove'; }, 4000);
                    return;
                }
                button.disabled = true;
                api('/api/admin/donations/' + row.id + '/delete', {})
                    .then(() => toast('Removed'), (error) => toast(error.message))
                    .then(() => refresh(true));
            } }, 'Remove');
        };

        const shown = ev.prompt_shown;
        const share = (count) => (shown ? ' (' + Math.round((100 * count) / shown) + '%)' : '');
        return [
            h('div', { class: 'tiles' },
                tile('Recorded, last 30 days', money(d.month_cents), plural(d.month_count, 'donation')),
                tile('Recorded, all time', money(d.total_cents), plural(d.count, 'donation')),
                tile('Pop-up shown, 30 days', n(shown), 'times in the app'),
                tile('Tapped Donate, 30 days', n(ev.donate_click), shown ? Math.round((100 * ev.donate_click) / shown) + '% of the times it was shown' : 'nothing to compare yet')),
            set.donate_url ? null : h('div', { class: 'banner is-warning' },
                h('span', null, 'The support pop-up is hidden in the app until you save a donation link below.')),
            card('Asking for support', h('p', { class: 'sub' }, 'The app is free. This is the only place it asks for money.'),
                 settingsForm(parts, null, 'Save'),
                 set.donate_url ? h('p', { class: 'note' }, link('/?popup=1', 'See the pop-up as people see it'), ' (opens the app).') : null),
            card('What people did with the pop-up', h('p', { class: 'sub' }, 'Last 30 days.'),
                 table(['', ['Times', 'num']], [
                     ['Pop-up shown', n(shown)],
                     ['Tapped Donate', n(ev.donate_click) + share(ev.donate_click)],
                     ['Tapped Maybe later', n(ev.prompt_later) + share(ev.prompt_later)],
                     ['Tapped I have already donated', n(ev.already_donated) + share(ev.already_donated)],
                 ]),
                 h('p', { class: 'note' }, 'Tapping Donate opens your link. Whether the person finished paying is only known to your payment service, so record what actually arrives below.')),
            card('Record a donation', h('p', { class: 'sub' }, 'Type in what arrives so the totals here are right.'), addForm),
            card('Donations recorded', d.rows.length
                ? [table(['Date', ['Amount', 'num'], 'From', ['How', 'hide-s'], ['Note', 'hide-s'], ''],
                         d.rows.map((row) => [h('span', { class: 'nowrap' }, dayLabel(row.day)), money(row.amount_cents),
                                              row.name || '', row.method || '', row.note || '', removeButton(row)])),
                   h('p', { class: 'note' }, link('/api/admin/export.csv?what=donations', 'Download as a spreadsheet file (CSV)'))]
                : h('p', { class: 'empty' }, 'None recorded yet.')),
        ];
    }

    function pageUsage() {
        const u = state.usage;
        return [
            h('div', { class: 'tiles' },
                tile('Lookups today', n(u.today.lookups)),
                tile('People today', n(u.today.people)),
                tile('Lookups, last 7 days', n(u.week.lookups), n(u.week.lookups_before) + ' in the 7 days before'),
                tile('People, last 7 days', n(u.week.people), n(u.week.people_before) + ' in the 7 days before'),
                tile('Lookups, last 30 days', n(u.month.lookups)),
                tile('People, last 30 days', n(u.month.people))),
            card('Lookups per day', h('p', { class: 'sub' }, 'Last 14 days.'), daysChart(u.days),
                 fold('usage-days', 'Show the numbers', table(['Day', ['Lookups', 'num'], ['People', 'num']],
                     u.days.slice().reverse().map((d) => [dayLabel(d.day, true), n(d.lookups), n(d.people)])), false)),
            card('Where people look from', h('p', { class: 'sub' }, 'Departure cities by lookups, last 7 days.'),
                 cityBars(u.top_origins)),
            card('How this is counted',
                 h('p', { class: 'sub' }, 'A lookup is one time someone opened the app, picked a city or a day, or tapped refresh. The app refreshing itself in the background is not counted.'),
                 h('p', { class: 'sub' }, '"People" means separate phones or browsers. The app gives each one a random number; no names, emails or locations are collected.'),
                 h('p', { class: 'note' }, link('/api/admin/export.csv?what=usage', 'Download the last 14 days as a spreadsheet file (CSV)'))),
        ];
    }

    function pageSettings() {
        const server = state.server;
        const current = h('input', { type: 'password', id: 'p-current', autocomplete: 'current-password', required: true });
        const fresh = h('input', { type: 'password', id: 'p-new', autocomplete: 'new-password', required: true });
        const again = h('input', { type: 'password', id: 'p-again', autocomplete: 'new-password', required: true });
        const message = h('span', { class: 'msg' });
        const button = h('button', { class: 'btn', type: 'submit' }, 'Change password');
        const passwordForm = h('form', {
            novalidate: true,
            onsubmit: (e) => {
                e.preventDefault();
                if (fresh.value !== again.value) { say(message, 'The two new passwords do not match.', 'bad'); return; }
                submit(button, message, () => api('/api/admin/password', { current: current.value, new: fresh.value })
                    .then(() => { dirty = false; toast('Password changed'); return refresh(true); }));
            },
        }, h('input', { type: 'text', autocomplete: 'username', value: 'GoWild Scanner back office', hidden: true, readonly: true }),
           h('div', { class: 'form' },
               h('div', { class: 'field' }, h('label', { for: 'p-current' }, 'Current password'), current),
               h('div', { class: 'field' }, h('label', { for: 'p-new' }, 'New password'), fresh,
                 h('div', { class: 'hint' }, 'At least ' + minPassword + ' characters.')),
               h('div', { class: 'field' }, h('label', { for: 'p-again' }, 'New password again'), again)),
           h('div', { class: 'actions' }, button, message));
        const here = location.origin;
        return [
            card('Password', server.password_managed_by_env
                ? h('p', { class: 'sub' }, 'This password is set where the server is hosted (GOWILD_ADMIN_PASSWORD), so it is changed there.')
                : [h('p', { class: 'sub' }, 'Changing it signs out every other device.'), passwordForm]),
            card('Addresses',
                 table(['Page', 'Address'], [
                     ['The app', link(here + '/', here + '/')],
                     ['Landing page', link(here + '/landing', here + '/landing')],
                     ['This back office', here + '/admin'],
                 ]),
                 h('p', { class: 'note' }, 'These work on any device that can reach this PC the same way you did.')),
            card('About this install',
                 table(['', ''], [
                     ['Everything is stored in', server.data_dir],
                     ['Running since', dateTime(server.started_at)],
                 ]),
                 h('p', { class: 'note' }, 'Forgot the password? On the PC, run reset-password.bat in the GoWild Scanner folder, then open this page again.')),
            card('Sign out', h('div', { class: 'actions' },
                 h('button', { class: 'btn plain', type: 'button', onclick: signOut }, 'Sign out of this device'))),
        ];
    }

    const PAGES = { overview: pageOverview, scanner: pageScanner, donations: pageDonations,
                    usage: pageUsage, settings: pageSettings };

    // ── the frame around the pages ───────────────────────────────────────

    const currentTab = () => {
        const name = location.hash.replace('#', '');
        return PAGES[name] ? name : 'overview';
    };

    function renderShell() {
        root.textContent = '';
        main = h('main', null);
        main.addEventListener('input', () => { dirty = true; updateStamp(); });
        add(root, [
            h('header', { class: 'top' }, h('div', { class: 'top-in' },
                h('div', { class: 'brand' }, h('div', { class: 'brand-name' }, 'GoWild Scanner'),
                  h('div', { class: 'brand-sub' }, 'Back office')),
                h('a', { class: 'top-btn', href: '/', target: '_blank', rel: 'noopener' }, 'Open app'),
                h('button', { class: 'top-btn', type: 'button', onclick: signOut }, 'Sign out'))),
            h('nav', { class: 'tabs', 'aria-label': 'Sections' }, h('div', { class: 'tabs-in' },
                TABS.map(([id, label]) => h('a', { class: 'tab', href: '#' + id, 'data-tab': id }, label)))),
            main,
        ]);
    }

    function renderPage() {
        if (!main || !main.isConnected) renderShell();
        const tab = currentTab();
        root.querySelectorAll('.tab').forEach((el) => {
            if (el.dataset.tab === tab) el.setAttribute('aria-current', 'page');
            else el.removeAttribute('aria-current');
        });
        redraws = [];
        main.textContent = '';
        add(main, PAGES[tab]());
        stampEl = h('p', { class: 'stamp' });
        main.appendChild(stampEl);
        updateStamp();
        redraws.forEach((draw) => draw());
    }

    function updateStamp() {
        if (!stampEl) return;
        const at = loadedAt ? loadedAt.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' }) : '';
        stampEl.textContent = failed
            ? 'Cannot reach GoWild Scanner right now. Showing what was loaded at ' + at + '.'
            : dirty || confirming
                ? 'Loaded at ' + at + '. Not refreshing while you make changes.'
                : 'Updated ' + at + '. Refreshes every ' + REFRESH_SECONDS + ' seconds.';
    }

    function canRedraw() {
        if (dirty || confirming) return false;
        const active = document.activeElement;
        return !(active && main && main.contains(active) && /^(INPUT|SELECT|TEXTAREA)$/.test(active.tagName));
    }

    function refresh(force) {
        return api('/api/admin/state').then((data) => {
            state = data;
            failed = false;
            loadedAt = new Date();
            if (force || canRedraw()) renderPage();
            else updateStamp();
        }, (error) => {
            if (error.status === 401) { boot(); return; }
            failed = true;
            updateStamp();
        });
    }

    function startTimer() {
        clearInterval(timer);
        timer = setInterval(() => { if (!document.hidden && state) refresh(false); }, REFRESH_SECONDS * 1000);
    }

    function signOut() {
        api('/api/admin/logout', {}).catch(() => {}).then(() => { state = null; boot(); });
    }

    // ── signing in ───────────────────────────────────────────────────────

    function door(title, intro, fields, buttonText, onSubmit, footer) {
        clearInterval(timer);
        main = null;
        const message = h('span', { class: 'msg' });
        const button = h('button', { class: 'btn', type: 'submit' }, buttonText);
        root.textContent = '';
        root.appendChild(h('div', { class: 'door' },
            h('div', null, h('p', { class: 'sub' }, 'GoWild Scanner'), h('h1', null, title)),
            h('form', { class: 'card', novalidate: true, onsubmit: (e) => {
                e.preventDefault();
                submit(button, message, () => onSubmit(message));
            } }, intro, fields, h('div', { class: 'actions' }, button, message)),
            footer || null));
        const first = root.querySelector('input:not([hidden])');
        if (first) first.focus();
    }

    function showSetup() {
        const code = h('input', { type: 'text', id: 's-code', autocomplete: 'off', autocapitalize: 'characters',
                                  spellcheck: 'false', placeholder: 'XXXX-XXXX', required: true });
        const first = h('input', { type: 'password', id: 's-p1', autocomplete: 'new-password', required: true });
        const second = h('input', { type: 'password', id: 's-p2', autocomplete: 'new-password', required: true });
        door('Set up the back office',
            h('p', { class: 'sub' }, 'Choose a password. To show it is you, type the setup code that is saved on the PC running GoWild Scanner, in the file ',
              h('code', null, 'data\\setup-code.txt'), ' inside the GoWild Scanner folder.'),
            [h('input', { type: 'text', autocomplete: 'username', value: 'GoWild Scanner back office', hidden: true, readonly: true }),
             h('div', { class: 'field' }, h('label', { for: 's-code' }, 'Setup code'), code),
             h('div', { class: 'field' }, h('label', { for: 's-p1' }, 'New password'), first,
               h('div', { class: 'hint' }, 'At least ' + minPassword + ' characters.')),
             h('div', { class: 'field' }, h('label', { for: 's-p2' }, 'New password again'), second)],
            'Save password and sign in',
            () => {
                if (first.value !== second.value) return Promise.reject(new Error('The two passwords do not match.'));
                return api('/api/admin/setup', { code: code.value, password: first.value }).then(enter);
            });
    }

    function showLogin() {
        const password = h('input', { type: 'password', id: 'l-pass', autocomplete: 'current-password', required: true });
        door('Back office',
            null,
            [h('input', { type: 'text', autocomplete: 'username', value: 'GoWild Scanner back office', hidden: true, readonly: true }),
             h('div', { class: 'field' }, h('label', { for: 'l-pass' }, 'Password'), password)],
            'Sign in',
            () => api('/api/admin/login', { password: password.value }).then(enter),
            h('p', { class: 'note' }, 'Forgot it? On the PC, run reset-password.bat in the GoWild Scanner folder, then open this page again.'));
    }

    function enter() {
        dirty = false;
        confirming = false;
        return refresh(true).then(startTimer);
    }

    function boot() {
        api('/api/admin/session').then((info) => {
            minPassword = info.min_password || 10;
            if (info.setup_needed) showSetup();
            else if (!info.signed_in) showLogin();
            else enter();
        }, (error) => {
            clearInterval(timer);
            main = null;
            root.textContent = '';
            root.appendChild(h('div', { class: 'door' }, h('h1', null, 'Back office'),
                h('div', { class: 'card' }, h('p', null, error.message),
                  h('div', { class: 'actions' }, h('button', { class: 'btn', type: 'button', onclick: boot }, 'Try again')))));
        });
    }

    window.addEventListener('hashchange', () => {
        if (!state || !main) return;
        dirty = false;
        confirming = false;
        renderPage();
        window.scrollTo(0, 0);
    });
    document.addEventListener('visibilitychange', () => { if (!document.hidden && state && main) refresh(false); });
    let resizeTimer = null;
    window.addEventListener('resize', () => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => redraws.forEach((draw) => draw()), 150);
    });

    boot();
})();
