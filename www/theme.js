//
// Light / dark theme switch. Loaded as a plain (non-module) script in <head>
// on every page, before the stylesheet paints, so a dark page never flashes
// light first.
//
// The theme is one attribute: <html data-theme="dark"> or "light". All the
// colours live in pb-ui.css as tokens; its :root[data-theme="dark"] block
// redefines them.
//
// The user's choice is one of three modes, stored per browser in
// localStorage under "theme" and set from the main page's Advanced controls:
//
//   "auto"  (default) dark while the sun is down where the browser is
//   "on"    always dark
//   "off"   always light
//
// "Where the browser is" is deliberately rough and needs no permission: the
// browser's time zone names a region, and each region has a representative
// city. US Eastern time counts as Boston and US Pacific time as San
// Francisco. An unlisted zone falls back to its UTC offset (15 degrees of
// longitude per hour) at a mid latitude, which is still right to within about
// half an hour.
//
(function () {
    'use strict';

    var STORAGE_KEY = 'theme';
    var MODES = ['auto', 'on', 'off'];

    // [latitude, longitude] in degrees, north and east positive.
    var BOSTON = [42.36, -71.06];
    var SAN_FRANCISCO = [37.77, -122.42];
    var ZONES = {
        'America/New_York': BOSTON,
        'America/Detroit': BOSTON,
        'America/Toronto': BOSTON,
        'America/Indiana/Indianapolis': BOSTON,
        'America/Kentucky/Louisville': BOSTON,
        'America/Chicago': [41.88, -87.63],
        'America/Denver': [39.74, -104.99],
        'America/Phoenix': [33.45, -112.07],
        'America/Los_Angeles': SAN_FRANCISCO,
        'America/Vancouver': SAN_FRANCISCO,
        'America/Anchorage': [61.22, -149.90],
        'Pacific/Honolulu': [21.31, -157.86],
        'Europe/London': [51.51, -0.13],
        'Europe/Dublin': [53.35, -6.26],
        'Europe/Paris': [48.86, 2.35],
        'Europe/Berlin': [52.52, 13.40],
        'Europe/Amsterdam': [52.37, 4.90],
        'Europe/Zurich': [47.38, 8.54],
        'Asia/Jerusalem': [31.78, 35.22],
        'Asia/Kolkata': [19.08, 72.88],
        'Asia/Singapore': [1.35, 103.82],
        'Asia/Shanghai': [31.23, 121.47],
        'Asia/Tokyo': [35.68, 139.69],
        'Australia/Sydney': [-33.87, 151.21],
        'Pacific/Auckland': [-36.85, 174.76]
    };

    function radians(deg) { return deg * Math.PI / 180; }

    // Where to assume the browser is, from its time zone alone.
    function location(timeZone, now) {
        if (timeZone && ZONES[timeZone]) return ZONES[timeZone];

        // Unlisted zone: work from the UTC offset. getTimezoneOffset() is
        // minutes WEST of UTC, and includes daylight time, so take the
        // standard (larger) of the January and July values.
        var year = (now || new Date()).getFullYear();
        var january = new Date(year, 0, 1).getTimezoneOffset();
        var july = new Date(year, 6, 1).getTimezoneOffset();
        var standard = Math.max(january, july);
        if (standard === 300) return BOSTON;           // UTC-5
        if (standard === 480) return SAN_FRANCISCO;    // UTC-8
        // Daylight time in January means the southern hemisphere.
        var southern = january < july;
        return [southern ? -35 : 40, -standard / 4];   // 4 minutes per degree
    }

    // Is the sun below the horizon at this instant and place? Low-precision
    // solar position (good to a fraction of a degree, i.e. a minute or two),
    // from the Astronomical Almanac's approximate formulas.
    function sunIsDown(date, latitude, longitude) {
        var days = date.getTime() / 86400000 + 2440587.5 - 2451545.0;   // since J2000
        var meanAnomaly = radians(357.529 + 0.98560028 * days);
        var meanLongitude = 280.459 + 0.98564736 * days;
        var eclipticLongitude = radians(
            meanLongitude + 1.915 * Math.sin(meanAnomaly) + 0.020 * Math.sin(2 * meanAnomaly));
        var obliquity = radians(23.439 - 0.00000036 * days);
        var rightAscension = Math.atan2(
            Math.cos(obliquity) * Math.sin(eclipticLongitude), Math.cos(eclipticLongitude));
        var declination = Math.asin(Math.sin(obliquity) * Math.sin(eclipticLongitude));
        var siderealDegrees = (18.697374558 + 24.06570982441908 * days) * 15 + longitude;
        var hourAngle = radians(siderealDegrees) - rightAscension;
        var lat = radians(latitude);
        var altitude = Math.asin(
            Math.sin(lat) * Math.sin(declination) +
            Math.cos(lat) * Math.cos(declination) * Math.cos(hourAngle));
        // -0.833 degrees is the conventional sunrise/sunset altitude
        // (refraction plus the sun's radius).
        return altitude < radians(-0.833);
    }

    function getMode() {
        try {
            var saved = localStorage.getItem(STORAGE_KEY);
            if (MODES.indexOf(saved) !== -1) return saved;
        } catch (e) { /* storage unavailable: behave as auto */ }
        return 'auto';
    }

    function isDark(mode, now) {
        mode = mode || getMode();
        if (mode === 'on') return true;
        if (mode === 'off') return false;
        now = now || new Date();
        var timeZone;
        try { timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) { /* old browser */ }
        var place = location(timeZone, now);
        return sunIsDown(now, place[0], place[1]);
    }

    function apply() {
        var theme = isDark() ? 'dark' : 'light';
        var root = document.documentElement;
        if (root.getAttribute('data-theme') !== theme) {
            root.setAttribute('data-theme', theme);
            window.dispatchEvent(new CustomEvent('pb-theme-change', { detail: { theme: theme } }));
        }
        return theme;
    }

    function setMode(mode) {
        if (MODES.indexOf(mode) === -1) return;
        try { localStorage.setItem(STORAGE_KEY, mode); } catch (e) { /* this page only */ }
        apply();
    }

    apply();
    // Auto mode has to notice sunset and sunrise while a page stays open
    // (the board is left running for days), and a change made in another tab.
    setInterval(apply, 60 * 1000);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) apply(); });
    window.addEventListener('storage', function (event) { if (event.key === STORAGE_KEY) apply(); });

    window.PBTheme = {
        MODES: MODES,
        getMode: getMode,
        setMode: setMode,
        isDark: isDark,
        apply: apply,
        // Exposed for tests.
        sunIsDown: sunIsDown,
        location: location
    };
})();
