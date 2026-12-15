<?php require_once('puzzlebosslib.php'); // set pb_csrf cookie before any output ?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Configuration Management</title>
  <script src="./theme.js"></script>
  <link rel="stylesheet" href="./pb-ui.css">
  <script type="module" src="./pb-utils.js"></script>
</head>
<body class="app-page">

<?php
require_once('puzzlebosslib.php');

$uid = getauthenticateduser();
$allowed = checkpriv("puzztech", $uid);

if (!$allowed) {
?>
<div class="status-header">
  <h1>ACCESS DENIED</h1>
</div>
<?= render_navbar() ?>
<p>Access to this page is restricted to users with the <strong>puzztech</strong> role. Contact puzzleboss or puzztech for assistance.</p>
</body>
</html>
<?php
  exit(2);
}

// /huntinfo config (loaded by puzzlebosslib.php) is redacted — this admin
// page needs real secret values for editing, so fetch unredacted config via
// the internal token. Safe: the puzztech gate above already exited otherwise.
$fullconfig = readapi_internal('/config');
$huntinfo = gethuntinfo();
$configArr = (array) ($fullconfig->config ?? new stdClass());
ksort($configArr);

// Server-side secrecy classification: keys the API would redact (the
// config.secret flag OR the name heuristic). Drives display masking and the
// per-key secret toggle, so the UI always agrees with the API.
$serverSecretKeys = (array) ($fullconfig->secret_keys ?? []);

// Mirror of the API's name-pattern heuristic (pblib.is_secret_config_key).
// Cosmetic only: decides whether the secret toggle is locked (a name-matched
// key stays redacted regardless of its flag, so unchecking would be a lie).
// Authoritative classification always comes from $serverSecretKeys above.
function pb_secret_name_heuristic($key) {
  $upper = strtoupper($key);
  if ($upper === 'SERVICE_ACCOUNT_JSON') return true;
  foreach (['API_KEY', 'SECRET', 'PASSWORD', 'TOKEN', 'WEBHOOK'] as $pat) {
    if (strpos($upper, $pat) !== false) return true;
  }
  return false;
}

// Category definitions: key => [label, description]
$categories = [
  'hunt' => ['Current Hunt Adjustments', 'Settings you may change during the hunt'],
  'signup' => ['Account Signup', 'Registration page credentials and email settings'],
  'general' => ['General', 'Core team and hunt settings'],
  'bigjimmy' => ['BigJimmy Bot', 'Sheet activity polling bot configuration'],
  'google' => ['Google Sheets & Drive', 'Google API and sheet template settings'],
  'discord' => ['Discord (Puzzcord)', 'Discord bot integration'],
  'pbmail' => ['Hunt Email (pbmail)', 'Where pbmail_inbox.py posts mail sent to the team address'],
  'puzzcord' => ['Puzzcord Bot Settings', 'Read only by the puzzcord bot (overlays its hunt_config) — not used by Puzzleboss itself'],
  'redis' => ['Redis', 'Response caching layer'],
  'llm' => ['LLM & AI', 'Gemini AI, natural language queries, and wiki RAG'],
  'metadata' => ['Status & Metrics Metadata', 'JSON definitions for puzzle statuses and bot metrics'],
  'other' => ['Other', 'Uncategorized configuration values'],
];

// Map config keys to categories
$keyCategoryMap = [
  'bookmarklet_js' => 'hunt',
  'hunt_domain' => 'hunt',

  'TEAMNAME' => 'general',
  'HUNT_FOLDER_NAME' => 'general',
  'DOMAINNAME' => 'general',
  'LOGLEVEL' => 'general',
  'ADMIN_TOKEN_ENFORCE' => 'general',
  'debugging_usernames' => 'general',
  'ALLOW_USERNAME_OVERRIDE' => 'general',

  'BIGJIMMY_ABANDONED_STATUS' => 'bigjimmy',
  'BIGJIMMY_ABANDONED_TIMEOUT_MINUTES' => 'bigjimmy',
  'BIGJIMMY_ACTIVATION_RETRIES_PER_PASS' => 'bigjimmy',
  'BIGJIMMY_AUTOASSIGN' => 'bigjimmy',
  'BIGJIMMY_GOOGLE_API_QPM' => 'bigjimmy',
  'BIGJIMMY_QUOTAFAIL_DELAY' => 'bigjimmy',
  'BIGJIMMY_QUOTAFAIL_MAX_RETRIES' => 'bigjimmy',
  'BIGJIMMY_THREADCOUNT' => 'bigjimmy',

  'SKIP_GOOGLE_API' => 'google',
  'GOOGLE_ACCOUNT_CHANGES_DISABLED' => 'google',
  'SERVICE_ACCOUNT_JSON' => 'google',
  'SERVICE_ACCOUNT_FILE' => 'google',
  'SERVICE_ACCOUNT_SUBJECT' => 'google',
  'SHEETS_TEMPLATE_ID' => 'google',
  'GOOGLE_APPS_SCRIPT_CODE' => 'google',
  'GOOGLE_APPS_SCRIPT_MANIFEST' => 'google',
  'PUZZLE_SHEET_TEMPLATE_ID' => 'google',
  'PUZZLE_SHEET_TEMPLATE_SCRIPT_ID' => 'google',
  'SKIP_PUZZCORD' => 'discord',
  'PUZZCORD_HOST' => 'discord',
  'PUZZCORD_PORT' => 'discord',

  'DISCORD_EMAIL_WEBHOOK' => 'pbmail',
  'SLACK_EMAIL_WEBHOOK' => 'pbmail',

  // Consumed by puzzcord only, via SQL.get_hunt_config(), which overlays this
  // table on top of the bot's config.json hunt_config block. Stored here (not
  // in config.json) so they survive a utility-server rebuild and are editable
  // without SSHing to the box. Puzzleboss itself never reads these.
  // Note: team name, team domain, and the signup credentials are deliberately
  // absent — puzzcord aliases those to TEAMNAME / DOMAINNAME / ACCT_USERNAME /
  // ACCT_PASSWORD so the value lives in exactly one key.
  'feedback_doc' => 'puzzcord',
  'hq_room' => 'puzzcord',
  'hunt_begins' => 'puzzcord',
  'hunt_ends' => 'puzzcord',
  'printer_setup_link' => 'puzzcord',
  'scrape_url' => 'puzzcord',
  'scrape_cookie' => 'puzzcord',
  'timezone' => 'puzzcord',
  'wifi_network' => 'puzzcord',
  'wifi_password' => 'puzzcord',
  'wifi_qr' => 'puzzcord',
  'wrapped_icon' => 'puzzcord',
  'zoom_link' => 'puzzcord',
  'DISCORD_ONBOARD_MESSAGE' => 'puzzcord',

  'REDIS_ENABLED' => 'redis',
  'REDIS_HOST' => 'redis',
  'REDIS_PORT' => 'redis',

  'GEMINI_API_KEY' => 'llm',
  'GEMINI_MODEL' => 'llm',
  'GEMINI_THINKING_LEVEL' => 'llm',
  'GEMINI_EMBEDDING_MODEL' => 'llm',
  'GEMINI_SYSTEM_INSTRUCTION' => 'llm',
  'WIKI_URL' => 'llm',
  'WIKI_CHROMADB_PATH' => 'llm',
  'WIKI_EXCLUDE_PREFIXES' => 'llm',
  'WIKI_NAMESPACES' => 'llm',
  'REPO_INDEX_ENABLED' => 'llm',
  'REPO_INDEX_PUZZCORD_REF' => 'llm',
  'WIKI_PRIORITY_PAGES' => 'llm',

  'ACCT_USERNAME' => 'signup',
  'ACCT_PASSWORD' => 'signup',
  'ACCT_URI' => 'signup',
  'REGEMAIL' => 'signup',
  'MAILRELAY' => 'signup',
  'RECAPTCHA_SITE_KEY' => 'signup',
  'RECAPTCHA_SECRET_KEY' => 'signup',

  'ACTIVITY_SOURCES' => 'general',
  'BIN_URI' => 'general',

  'STATUS_METADATA' => 'metadata',
  'METRICS_METADATA' => 'metadata',

  // Read only by www/old.php, the unmaintained 2024-hunt scraper.
  'hunt_cookie' => 'general',
  'hunt_team_username' => 'general',
  'HINT_WAIT_MINUTES' => 'general',
];

// Key descriptions for helpful tooltips
$keyDescriptions = [
  'bookmarklet_js' => 'JavaScript bookmarklet for adding puzzles from the hunt site',
  'hunt_domain' => 'Domain of the current hunt website (e.g. puzzlehunt.example.com)',
  // Per-hunt settings read by puzzcord (SQL.get_hunt_config overlays this table
  // over its config.json). Set these each hunt year.
  'feedback_doc' => 'Puzzcord: link to the team feedback doc (shown by !feedback)',
  'hq_room' => 'Puzzcord: physical/virtual location of hunt HQ, shown in bot messages',
  'hunt_begins' => 'Puzzcord: hunt start time, ISO 8601 local time (e.g. 2027-01-15T13:00:00)',
  'hunt_ends' => 'Puzzcord: hunt end time, ISO 8601 local time',
  'printer_setup_link' => 'Puzzcord: link to printer setup instructions for on-site solvers',
  'scrape_url' => 'Puzzcord !sync: hunt site "all puzzles" page URL to scrape for new rounds/puzzles',
  'scrape_cookie' => 'Puzzcord !sync: authenticated session cookie for the hunt website (SECRET — grants access as your team)',
  'timezone' => 'Puzzcord: timezone for hunt times (e.g. US/Eastern)',
  'wifi_network' => 'Puzzcord: WiFi SSID shown to on-site solvers',
  'wifi_password' => 'Puzzcord: WiFi password shown to on-site solvers',
  'wifi_qr' => 'Puzzcord: URL of a WiFi QR-code image',
  'wrapped_icon' => 'Puzzcord: icon URL used in end-of-hunt "wrapped" summary embeds',
  'zoom_link' => 'Puzzcord: team Zoom/video call link',
  'DISCORD_ONBOARD_MESSAGE' => 'Puzzcord: the direct message !onboard sends a new member (Discord markdown, 2000 characters at most). Placeholders: {team_name}, {team_domain}, {registration_username}, {registration_password}, {cb}. Empty = !onboard sends nothing. Run !reload in Discord after editing.',
  'TEAMNAME' => 'Display name for your team',
  'HUNT_FOLDER_NAME' => 'Google Drive folder name for the hunt',
  'DOMAINNAME' => 'Primary domain for the team',
  'LOGLEVEL' => 'Log verbosity: 0=emergency … 5=trace',
  'ALLOW_USERNAME_OVERRIDE' => 'Read from puzzleboss.yaml ONLY. This row is ignored by the API (a warning is logged if it is set here), so a runtime config write can never enable ?assumedid= impersonation. Change it in the deployed puzzleboss.yaml.',
  'ADMIN_TOKEN_ENFORCE' => 'When true, admin API endpoints (config writes, rbac, deleteuser, deletepuzzle, migrate, newusers GET and DELETE, google/users, google/sheet_template, backups) require the internal token; when false/absent they only log a warning for tokenless calls (warn-only rollout mode)',
  'BIGJIMMY_ABANDONED_STATUS' => 'Status to set when a puzzle is abandoned',
  'BIGJIMMY_ABANDONED_TIMEOUT_MINUTES' => 'Minutes of inactivity before marking abandoned',
  'BIGJIMMY_AUTOASSIGN' => 'Auto-assign solvers to puzzles from sheets',
  'BIGJIMMY_ACTIVATION_RETRIES_PER_PASS' => 'How many unsolved puzzles without the sheet tracker (sheetenabled=0) BigJimmy retries Apps Script activation on per pass (default 2, 0 = off). After a 429 from Google it pauses all retries for 5 minutes, doubling up to an hour.',
  'BIGJIMMY_GOOGLE_API_QPM' => 'Google API rate limit for BigJimmy, in queries per minute — a global limiter shared across all polling threads (default 55)',
  'BIGJIMMY_QUOTAFAIL_DELAY' => 'Seconds to wait after a Google quota failure',
  'BIGJIMMY_QUOTAFAIL_MAX_RETRIES' => 'Max retries after quota failures',
  'BIGJIMMY_THREADCOUNT' => 'Number of parallel threads for sheet polling',
  'SKIP_GOOGLE_API' => 'Disable all Google Sheets/Drive integration',
  'SERVICE_ACCOUNT_JSON' => 'Full contents of the Google service account JSON key file (preferred over SERVICE_ACCOUNT_FILE)',
  'SERVICE_ACCOUNT_FILE' => 'Path to Google service account JSON key file on disk (fallback if SERVICE_ACCOUNT_JSON is not set)',
  'GOOGLE_ACCOUNT_CHANGES_DISABLED' => 'When true, this deployment never creates, deletes or changes Google Workspace accounts, while sheets and folders still work. Set in the test environment, whose solver table is a copy of real people. Leave unset in production.',
  'SERVICE_ACCOUNT_SUBJECT' => 'Domain admin email for service account impersonation (e.g. admin@yourdomain.org)',
  'SHEETS_TEMPLATE_ID' => 'Google Sheet ID used as template for new puzzles',
  'GOOGLE_APPS_SCRIPT_CODE' => 'Apps Script source deployed to each new puzzle sheet (e.g. the contents of scripts/puzzle_tools_addon_latest.gs). Empty = a built-in minimal onEdit activity tracker.',
  'GOOGLE_APPS_SCRIPT_MANIFEST' => 'appsscript.json manifest for the deployed add-on (must be valid JSON; falls back to the built-in default if empty or invalid)',
  'PUZZLE_SHEET_TEMPLATE_ID' => 'Drive ID of the tracked template that new puzzle sheets are copied from. The copy already carries the Apps Script tracker, so no per-sheet Apps Script project is created (Google allows one user only about 25 of those an hour). Set by "Build / refresh tracked template" under GOOGLE_APPS_SCRIPT_CODE; empty = the old behaviour (SHEETS_TEMPLATE_ID or a blank sheet, then a per-sheet Apps Script project). Takes precedence over SHEETS_TEMPLATE_ID.',
  'PUZZLE_SHEET_TEMPLATE_SCRIPT_ID' => 'Apps Script project bound to the tracked template (set with PUZZLE_SHEET_TEMPLATE_ID). "Build / refresh tracked template" pushes new GOOGLE_APPS_SCRIPT_CODE to it without creating a new project.',
  'SKIP_PUZZCORD' => 'Disable Discord integration',
  'PUZZCORD_HOST' => 'Hostname of the puzzcord daemon',
  'PUZZCORD_PORT' => 'Port of the puzzcord daemon',
  'DISCORD_EMAIL_WEBHOOK' => 'Discord webhook URL for pbmail_inbox.py hunt-email notifications',
  'SLACK_EMAIL_WEBHOOK' => 'Slack incoming-webhook URL for pbmail_inbox.py hunt-email notifications (works alongside or instead of DISCORD_EMAIL_WEBHOOK)',
  'debugging_usernames' => 'Comma-separated usernames for whom the PHP frontend enables full error reporting and display',
  'REDIS_ENABLED' => 'Enable Redis caching (/all blob + write-through lastact)',
  'REDIS_HOST' => 'Redis server hostname',
  'REDIS_PORT' => 'Redis server port',
  'GEMINI_API_KEY' => 'Google Gemini API key for LLM queries',
  'GEMINI_MODEL' => 'Gemini model for /v1/query and PuzzBot chat (e.g. gemini-3.5-flash-lite). Needs function-calling support.',
  'GEMINI_THINKING_LEVEL' => 'How much the model reasons before answering: minimal, low, medium, high or xhigh (not every model accepts every level; low works on all). Higher is slower. A missing row means low; an empty value or "default" leaves it to the model.',
  'GEMINI_EMBEDDING_MODEL' => 'Gemini embedding model for wiki RAG search (default gemini-embedding-001). CHANGING THIS REQUIRES A FULL RE-INDEX (scripts/wiki_indexer.py --full) — vectors from different models are not comparable, and search refuses a mismatched index.',
  'GEMINI_SYSTEM_INSTRUCTION' => 'System prompt for the Gemini LLM assistant. A pointer to the API reference at https://DOMAINNAME/apidocs/ is added automatically unless the prompt already mentions /apidocs.',
  'WIKI_URL' => 'Base URL of the wiki AS REACHABLE FROM THE API CONTAINER, ending in /wiki/ (the indexer appends api.php). Must be an unauthenticated API listener: in the ECS deployment that is http://mediawiki.puzzleboss.local:8080/wiki/ (the no-OIDC robot listener). The public OIDC-protected URL and localhost will not work.',
  'WIKI_CHROMADB_PATH' => 'File path to ChromaDB vector store',
  'WIKI_EXCLUDE_PREFIXES' => 'Wiki page prefixes to skip during indexing',
  'WIKI_NAMESPACES' => 'MediaWiki namespace numbers PuzzBot indexes, comma-separated. 0 = main pages, 2 = User: pages, 4 = Project. Unset means 0,2. Takes effect at the next index run (the next API start or deploy, or a manual wiki_indexer.py).',
  'REPO_INDEX_ENABLED' => 'Whether PuzzBot indexes this software\'s own code and docs (and, for puzztech users, the operations runbooks) so it can answer how-does-it-work questions. true/false, default true. Takes effect at the next API start or deploy.',
  'REPO_INDEX_PUZZCORD_REF' => 'Branch, tag or commit of dannybd/puzzcord to fetch and add to PuzzBot\'s code index. Blank (default) leaves puzzcord out. Takes effect at the next API start or deploy.',
  'WIKI_PRIORITY_PAGES' => 'Comma-separated priority pages for RAG',
  'ACCT_USERNAME' => 'Username for the registration page access gate',
  'ACCT_PASSWORD' => 'Password for the registration page access gate',
  'ACCT_URI' => 'URL to the account registration page',
  'BIN_URI' => 'URL root for the Puzzleboss web UI',
  'REGEMAIL' => 'Admin email address for registration',
  'MAILRELAY' => 'SMTP relay server for outbound email',
  'RECAPTCHA_SITE_KEY' => 'Google reCAPTCHA v3 site key (public — shown in browser). Set or clear together with RECAPTCHA_SECRET_KEY: CAPTCHA is skipped only when the secret is empty, so clearing just this key makes every signup fail CAPTCHA.',
  'RECAPTCHA_SECRET_KEY' => 'Google reCAPTCHA v3 secret key (server-side verification). Empty disables CAPTCHA (dev); clear RECAPTCHA_SITE_KEY with it.',
  'ACTIVITY_SOURCES' => 'Comma-separated list of valid activity sources. ⚠️ Must match the ENUM values in the activity.source column in the database — adding a value here without a corresponding ALTER TABLE will cause inserts to fail.',
  'STATUS_METADATA' => 'JSON array defining puzzle statuses (emoji, text, order)',
  'METRICS_METADATA' => 'JSON object defining Prometheus metric definitions for botstats. Activity-table metrics (puzzleboss_activity_total) are automatically exported by type and source and are not configured here. The values themselves are fed in by whatever produces them (bigjimmybot, puzzcord, the API) via POST /botstats/<key> for a single stat or POST /botstats for a batch; this config only supplies the Prometheus type and help text for each, and a stat posted without an entry here is still exported, guessing counter for names ending in _total and gauge otherwise.',
  'hunt_cookie' => 'LEGACY (www/old.php only) — session cookie used by the unmaintained 2024-hunt scraper. Not read by the current UI or API; safe to leave empty.',
  'hunt_team_username' => 'LEGACY (www/old.php only) — team name sent in the User-Agent by the unmaintained 2024-hunt scraper. Not read by the current UI or API.',
  'HINT_WAIT_MINUTES' => 'LEGACY (www/old.php only) — minutes the 2024 scraper waited between hint requests, defaulting to 60. The current hint queue does not use it.',
];

// Known boolean keys (values are "true"/"false" strings)
$booleanKeys = ['ALLOW_USERNAME_OVERRIDE', 'BIGJIMMY_AUTOASSIGN', 'SKIP_GOOGLE_API', 'SKIP_PUZZCORD', 'REDIS_ENABLED'];

// Known numeric keys
$numericKeys = ['LOGLEVEL', 'BIGJIMMY_ABANDONED_TIMEOUT_MINUTES', 'BIGJIMMY_ACTIVATION_RETRIES_PER_PASS', 'BIGJIMMY_GOOGLE_API_QPM',
                'BIGJIMMY_QUOTAFAIL_DELAY', 'BIGJIMMY_QUOTAFAIL_MAX_RETRIES', 'BIGJIMMY_THREADCOUNT',
                'PUZZCORD_PORT', 'REDIS_PORT'];

// Keys with long/JSON values that need textareas
$textareaKeys = ['GEMINI_SYSTEM_INSTRUCTION', 'bookmarklet_js', 'debugging_usernames',
                 'GOOGLE_APPS_SCRIPT_CODE', 'GOOGLE_APPS_SCRIPT_MANIFEST',
                 'DISCORD_ONBOARD_MESSAGE'];

// Keys with custom structured editors (handled separately in the rendering loop)
$specialKeys = ['STATUS_METADATA', 'METRICS_METADATA', 'BIGJIMMY_ABANDONED_STATUS'];

// Deprecated keys to hide (removed from system, may linger in DB)
$hiddenKeys = ['LDAP_ADMINDN', 'LDAP_ADMINPW', 'LDAP_DOMAIN', 'LDAP_HOST', 'LDAP_LDAP0',
               'SHEETS_ADDON_REFRESH_HEADERS', 'SHEETS_ADDON_COOKIES', 'SHEETS_ADDON_INVOKE_PARAMS',
               // Unused since the global rate limiter (BIGJIMMY_GOOGLE_API_QPM) replaced it
               'BIGJIMMY_PUZZLEPAUSETIME'];

// Group config by category
$grouped = [];
foreach ($categories as $catKey => $catInfo) {
  $grouped[$catKey] = [];
}
foreach ($configArr as $key => $value) {
  if (in_array($key, $hiddenKeys)) continue;
  $cat = $keyCategoryMap[$key] ?? 'other';
  if (!isset($grouped[$cat])) $cat = 'other';
  $grouped[$cat][$key] = $value;
}

// Remove empty categories
$grouped = array_filter($grouped, function($items) { return count($items) > 0; });
?>

<div class="status-header">
  <h1>Configuration</h1>
</div>

<?= render_navbar() ?>

<!-- Warning modal -->
<div class="modal-overlay active" id="warn-modal">
  <div class="modal is-warning">
    <h3>⚠️ Configuration Editor</h3>
    <p>This page controls <strong>live system configuration</strong> for the entire hunt infrastructure.</p>
    <div class="warning">
      <ul>
        <li>Changes take effect within <strong>30 seconds</strong> across all API workers and BigJimmyBot</li>
        <li>Changes are <strong>immediate and not reversible</strong></li>
        <li>Incorrect values can <strong>break the hunt</strong> for all solvers</li>
      </ul>
      If you are unsure about a setting, <strong>ask puzztech first</strong>.
    </div>
    <div class="modal-buttons">
      <button class="btn-secondary" onclick="window.history.back()">Go Back</button>
      <button onclick="dismissWarning()">I understand, continue</button>
    </div>
  </div>
</div>

<div id="config-content" style="display: none;">

<div id="status-area"></div>

<!-- Secret redaction explainer -->
<div class="info-box">
  <p class="flush">
    <strong>🔒 Secrets are redacted in the API.</strong> Values marked secret come back as
    <code>********</code> from <code>GET /config</code> and <code>/huntinfo</code> — only this page
    (via a server-side internal token) sees the real values. The 🔒 checkbox on each row controls a
    key's secret flag; keys whose names contain <code>API_KEY</code>/<code>SECRET</code>/<code>PASSWORD</code>/<code>TOKEN</code>/<code>WEBHOOK</code>
    (or <code>SERVICE_ACCOUNT_JSON</code>) are always redacted, so their checkbox is locked.
    Flag any sensitive key whose name doesn't match those patterns.
  </p>
</div>

<div class="toolbar">
  <input type="text" class="filter-input" id="filter" placeholder="Filter by key name..." oninput="filterConfig()">
  <button onclick="location.reload()">Refresh</button>
  <span class="config-count"><?= count($configArr) - count(array_intersect_key($configArr, array_flip($hiddenKeys))) ?> config values</span>
</div>

<?php foreach ($grouped as $catKey => $items):
  $catInfo = $categories[$catKey];
?>
<div class="info-box config-category" data-category="<?= $catKey ?>">
  <div class="info-box-header category-header" onclick="toggleCategory('<?= $catKey ?>')">
    <span class="collapse-icon" id="icon-<?= $catKey ?>">▼</span>
    <h3><?= htmlspecialchars($catInfo[0]) ?></h3>
  </div>
  <div class="category-body" id="body-<?= $catKey ?>">
    <?php foreach ($items as $key => $value):
      $desc = $keyDescriptions[$key] ?? '';
      $isSpecial = in_array($key, $specialKeys);
      $isBool = in_array($key, $booleanKeys);
      $isNum = in_array($key, $numericKeys);
      $isTextarea = !$isSpecial && (in_array($key, $textareaKeys) || strlen($value) > 120);
      // Display masking follows the server's classification (secret flag OR
      // name heuristic, from the /config response's secret_keys). A long
      // secret (SERVICE_ACCOUNT_JSON) needs a textarea, which cannot be a
      // password field, so it stays hidden behind a button until asked for.
      $isSecret = in_array($key, $serverSecretKeys);
      // Locked toggle = key name alone forces redaction (see mirror fn above)
      $isNameEnforced = pb_secret_name_heuristic($key);
    ?>

    <?php if ($key === 'BIGJIMMY_ABANDONED_STATUS'): ?>
    <!-- BIGJIMMY_ABANDONED_STATUS: status dropdown -->
    <div class="config-row" data-key="<?= htmlspecialchars($key) ?>">
      <div class="config-key">
        <?= htmlspecialchars($key) ?>
        <?php if ($desc): ?><span class="key-description"><?= htmlspecialchars($desc) ?></span><?php endif; ?>
      </div>
      <div class="config-value">
        <select class="status-select config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>">
          <?php foreach ($huntinfo->statuses as $s): ?>
            <option value="<?= htmlspecialchars($s->name) ?>" <?= $s->name === $value ? 'selected' : '' ?>><?= $s->emoji ?> <?= htmlspecialchars($s->name) ?></option>
          <?php endforeach; ?>
        </select>
      </div>
      <div class="config-actions">
        <button class="btn-save" onclick="saveConfig(this, '<?= htmlspecialchars($key, ENT_QUOTES) ?>')">Save</button>
        <button class="btn-revert btn-secondary" onclick="revertConfig('<?= htmlspecialchars($key, ENT_QUOTES) ?>')">Revert</button>
      </div>
    </div>

    <?php elseif ($key === 'STATUS_METADATA'):
      $statuses = json_decode($value, true) ?: [];
    ?>
    <!-- STATUS_METADATA: structured editor -->
    <div class="config-row wide-editor" data-key="<?= htmlspecialchars($key) ?>">
      <div class="config-key">
        <?= htmlspecialchars($key) ?>
        <?php if ($desc): ?><span class="key-description"><?= htmlspecialchars($desc) ?></span><?php endif; ?>
      </div>
      <div class="config-value">
        <div class="meta-editor" id="status-editor">
          <div class="editor-note">
            <strong>Note:</strong> Status names come from the <code>puzzle.status</code> ENUM column in the database schema.
            To add a completely new status, the ENUM must be altered in MySQL first
            (<code>ALTER TABLE puzzle MODIFY COLUMN status ENUM(…)</code>), then add a row here to define its emoji, display text, and sort order.
          </div>
          <table>
            <thead>
              <tr>
                <th>Status Name</th>
                <th>Emoji</th>
                <th>Text</th>
                <th>Order</th>
              </tr>
            </thead>
            <tbody id="status-rows">
              <?php foreach ($statuses as $i => $s): ?>
              <tr>
                <td class="col-name"><input type="text" value="<?= htmlspecialchars($s['name'] ?? '') ?>" data-field="name" readonly></td>
                <td class="col-emoji"><input type="text" value="<?= htmlspecialchars($s['emoji'] ?? '') ?>" data-field="emoji"></td>
                <td class="col-text"><input type="text" value="<?= htmlspecialchars($s['text'] ?? '') ?>" data-field="text"></td>
                <td class="col-order"><input type="number" value="<?= (int)($s['order'] ?? 50) ?>" data-field="order"></td>
                <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
              </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
        </div>
        <input type="hidden" class="config-input" data-key="STATUS_METADATA" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>">
      </div>
      <div class="config-actions">
        <button class="btn-save" onclick="serializeStatusEditor(); saveConfig(this, 'STATUS_METADATA')">Save</button>
        <button class="btn-revert btn-secondary" onclick="revertStatusEditor()">Revert</button>
      </div>
    </div>

    <?php elseif ($key === 'METRICS_METADATA'):
      $metrics = json_decode($value, true) ?: [];
    ?>
    <!-- METRICS_METADATA: structured editor -->
    <div class="config-row wide-editor" data-key="<?= htmlspecialchars($key) ?>">
      <div class="config-key">
        <?= htmlspecialchars($key) ?>
        <?php if ($desc): ?><span class="key-description"><?= htmlspecialchars($desc) ?></span><?php endif; ?>
      </div>
      <div class="config-value">
        <div class="meta-editor" id="metrics-editor">
          <div class="editor-note">
            Each metric is exposed at the <code>/metrics</code> Prometheus endpoint. The <strong>key</strong> must match the <code>botstats</code> table key,
            and <strong>type</strong> is gauge or counter.
          </div>
          <table>
            <thead>
              <tr>
                <th>Metric Key</th>
                <th>Type</th>
                <th>Description</th>
                <th></th>
              </tr>
            </thead>
            <tbody id="metrics-rows">
              <?php foreach ($metrics as $mkey => $m): ?>
              <tr>
                <td class="col-name"><input type="text" value="<?= htmlspecialchars($mkey) ?>" data-field="key"></td>
                <td class="col-type">
                  <select data-field="type">
                    <option value="gauge" <?= ($m['type'] ?? '') === 'gauge' ? 'selected' : '' ?>>gauge</option>
                    <option value="counter" <?= ($m['type'] ?? '') === 'counter' ? 'selected' : '' ?>>counter</option>
                  </select>
                </td>
                <td class="col-desc"><input type="text" value="<?= htmlspecialchars($m['description'] ?? '') ?>" data-field="description"></td>
                <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
              </tr>
              <?php endforeach; ?>
            </tbody>
          </table>
          <button class="btn-add-row" onclick="addMetricRow()">+ Add Metric</button>
        </div>
        <input type="hidden" class="config-input" data-key="METRICS_METADATA" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>">
      </div>
      <div class="config-actions">
        <button class="btn-save" onclick="serializeMetricsEditor(); saveConfig(this, 'METRICS_METADATA')">Save</button>
        <button class="btn-revert btn-secondary" onclick="revertMetricsEditor()">Revert</button>
      </div>
    </div>

    <?php else: ?>
    <!-- Generic config row -->
    <div class="config-row" data-key="<?= htmlspecialchars($key) ?>">
      <div class="config-key">
        <?= htmlspecialchars($key) ?>
        <?php if ($desc): ?>
          <span class="key-description"><?= htmlspecialchars($desc) ?></span>
        <?php endif; ?>
      </div>
      <div class="config-value">
        <?php if ($isBool): ?>
          <div class="bool-toggle" data-key="<?= htmlspecialchars($key) ?>">
            <span class="<?= $value === 'true' ? 'active-true' : '' ?>" onclick="setBool(this, 'true')">true</span>
            <span class="<?= $value === 'false' ? 'active-false' : '' ?>" onclick="setBool(this, 'false')">false</span>
          </div>
          <input type="hidden" class="config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>">
        <?php elseif ($isTextarea && $isSecret && $value !== ''): ?>
          <button type="button" class="btn-secondary btn-reveal-secret" onclick="toggleSecretTextarea(this)">🔒 Hidden (<?= strlen($value) ?> characters). Show to edit</button>
          <textarea class="config-input secret-textarea" style="display: none" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" rows="<?= min(10, max(3, substr_count($value, "\n") + 2)) ?>"><?= htmlspecialchars($value) ?></textarea>
        <?php elseif ($isTextarea): ?>
          <textarea class="config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" rows="<?= min(10, max(3, substr_count($value, "\n") + 2)) ?>"><?= htmlspecialchars($value) ?></textarea>
        <?php elseif ($isNum): ?>
          <input type="number" class="config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>">
        <?php elseif ($isSecret && $value !== ''): ?>
          <input type="password" class="config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>" onfocus="this.type='text'" onblur="if(this.value===this.dataset.orig)this.type='password'">
        <?php else: ?>
          <input type="text" class="config-input" data-key="<?= htmlspecialchars($key) ?>" data-orig="<?= htmlspecialchars($value) ?>" value="<?= htmlspecialchars($value) ?>">
        <?php endif; ?>
      </div>
      <div class="config-actions">
        <button class="btn-save" onclick="saveConfig(this, '<?= htmlspecialchars($key, ENT_QUOTES) ?>')">Save</button>
        <button class="btn-revert btn-secondary" onclick="revertConfig('<?= htmlspecialchars($key, ENT_QUOTES) ?>')">Revert</button>
        <label class="secret-flag" title="<?= $isNameEnforced
            ? 'Always redacted: the key name matches a secret pattern (API_KEY/SECRET/PASSWORD/TOKEN/WEBHOOK)'
            : 'Secret: redact this value in API responses' ?>">
          <input type="checkbox" class="secret-flag-input" data-key="<?= htmlspecialchars($key) ?>"
                 <?= $isSecret ? 'checked' : '' ?> <?= $isNameEnforced ? 'disabled' : '' ?>
                 onchange="saveSecretFlag(this, '<?= htmlspecialchars($key, ENT_QUOTES) ?>')">🔒
        </label>
      </div>
    </div>
    <?php endif; ?>

    <?php if ($key === 'GOOGLE_APPS_SCRIPT_CODE'):
      $templateId = (string) ($configArr['PUZZLE_SHEET_TEMPLATE_ID'] ?? '');
    ?>
    <!-- Tracked sheet template: built from the script code above -->
    <div class="config-row" id="sheet-template-row">
      <div class="config-key">
        Tracked sheet template
        <span class="key-description">New puzzle sheets are copied from this template, which already has the
          tracker bound, so they need no per-sheet Apps Script project (Google allows one user only about 25 of
          those an hour). After saving new script code above, press Build / refresh: it pushes the code to the
          template's script, or builds a new template if there is none. Sheets copied earlier keep their old code.</span>
      </div>
      <div class="config-value">
        <span id="sheet-template-current">
          <?php if ($templateId !== ''): ?>
            <a href="<?= htmlspecialchars('https://docs.google.com/spreadsheets/d/' . rawurlencode($templateId) . '/edit') ?>" target="_blank" rel="noopener"><?= htmlspecialchars($templateId) ?></a>
          <?php else: ?>
            Not built: new sheets get a per-sheet Apps Script project.
          <?php endif; ?>
        </span>
      </div>
      <div class="config-actions">
        <button id="btn-sheet-template" onclick="buildSheetTemplate(this, false)">Build / refresh tracked template</button>
        <button class="btn-secondary" onclick="buildSheetTemplate(this, true)">Rebuild from scratch</button>
      </div>
    </div>
    <?php endif; ?>

    <?php endforeach; ?>
  </div>
</div>
<?php endforeach; ?>

<!-- Add new config key -->
<div class="info-box config-category">
  <div class="info-box-header category-header" onclick="toggleCategory('addnew')">
    <span class="collapse-icon collapsed" id="icon-addnew">▼</span>
    <h3>Add New Config Key</h3>
  </div>
  <div class="category-body hidden" id="body-addnew">
    <div class="add-config">
      <input type="text" id="new-key" placeholder="CONFIG_KEY">
      <textarea id="new-value" placeholder="value"></textarea>
      <label class="secret-flag" title="Secret: redact this value in API responses (keys matching API_KEY/SECRET/PASSWORD/TOKEN/WEBHOOK are always redacted)">
        <input type="checkbox" id="new-secret">🔒 secret
      </label>
      <button class="btn-save" onclick="addNewConfig()">Add</button>
    </div>
  </div>
</div>

</div><!-- end #config-content -->

<script type="module">
const { API_PROXY: apiProxy, escapeHtml, escapeAttr, showStatus, getCsrfToken } = window.pbUtils;

function dismissWarning() {
  document.getElementById('warn-modal').classList.remove('active');
  document.getElementById('config-content').style.display = '';
}

function toggleCategory(catKey) {
  const body = document.getElementById('body-' + catKey);
  const icon = document.getElementById('icon-' + catKey);
  if (body.classList.contains('hidden')) {
    body.classList.remove('hidden');
    icon.classList.remove('collapsed');
  } else {
    body.classList.add('hidden');
    icon.classList.add('collapsed');
  }
}

function setBool(span, value) {
  const toggle = span.closest('.bool-toggle');
  const key = toggle.dataset.key;
  const hidden = toggle.parentElement.querySelector('input[type="hidden"]');

  // Clear active states
  toggle.querySelectorAll('span').forEach(s => {
    s.classList.remove('active-true', 'active-false');
  });

  // Set new active state
  span.classList.add(value === 'true' ? 'active-true' : 'active-false');
  hidden.value = value;
}

// A long secret sits in a hidden textarea; this shows it for editing and
// hides it again.
function toggleSecretTextarea(btn) {
  const area = btn.nextElementSibling;
  const hidden = area.style.display === 'none';
  area.style.display = hidden ? '' : 'none';
  btn.textContent = hidden ? '🔒 Hide' : '🔒 Hidden (' + area.value.length + ' characters). Show to edit';
  if (hidden) area.focus();
}

async function saveConfig(btn, key) {
  const input = document.querySelector('.config-input[data-key="' + CSS.escape(key) + '"]');
  const value = input.value;
  const statusArea = document.getElementById('status-area');

  btn.disabled = true;
  btn.textContent = 'Saving…';

  try {
    const resp = await fetch(apiProxy + '?apicall=config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-PB-CSRF': getCsrfToken()},
      body: JSON.stringify({cfgkey: key, cfgval: value})
    });
    const data = await resp.json();

    if (data.error) throw new Error(data.error);
    if (data.status !== 'ok') throw new Error('Unexpected response');
    window.onFetchSuccess?.();

    // Update the original value
    input.dataset.orig = value;

    // If it was a password field, re-hide it
    if (input.type === 'text' && input.onblur) {
      input.type = 'password';
    }

    // Flash green
    btn.textContent = 'Saved!';
    btn.classList.add('saved');
    const row = btn.closest('.config-row');
    row.classList.add('just-saved');

    setTimeout(() => {
      btn.textContent = 'Save';
      btn.classList.remove('saved');
      btn.disabled = false;
      row.classList.remove('just-saved');
    }, 1500);

    showStatus(statusArea, 'success', 'Updated <strong>' + escapeHtml(key) + '</strong> successfully.', 4000);
  } catch (err) {
    if (window.onFetchFailure?.()) return;
    btn.textContent = 'Save';
    btn.disabled = false;
    showStatus(statusArea, 'error', 'Failed to update <strong>' + escapeHtml(key) + '</strong>: ' + escapeHtml(err.message));
  }
}

function revertConfig(key) {
  const input = document.querySelector('.config-input[data-key="' + CSS.escape(key) + '"]');
  input.value = input.dataset.orig;

  // If it's a boolean, update the toggle display too
  const toggle = input.parentElement.querySelector('.bool-toggle');
  if (toggle) {
    const val = input.dataset.orig;
    toggle.querySelectorAll('span').forEach(s => {
      s.classList.remove('active-true', 'active-false');
    });
    const spans = toggle.querySelectorAll('span');
    if (val === 'true') spans[0].classList.add('active-true');
    else if (val === 'false') spans[1].classList.add('active-false');
  }

  // If it's a select (status dropdown), reset selected option
  if (input.tagName === 'SELECT') {
    input.value = input.dataset.orig;
  }
}

async function addNewConfig() {
  const keyInput = document.getElementById('new-key');
  const valInput = document.getElementById('new-value');
  const secretInput = document.getElementById('new-secret');
  const key = keyInput.value.trim();
  const value = valInput.value;
  const statusArea = document.getElementById('status-area');

  if (!key) {
    showStatus(statusArea, 'error', 'Please enter a config key.');
    return;
  }

  // Check if key already exists
  if (document.querySelector('.config-input[data-key="' + CSS.escape(key) + '"]')) {
    showStatus(statusArea, 'error', 'Key <strong>' + escapeHtml(key) + '</strong> already exists. Edit it above instead.');
    return;
  }

  try {
    const resp = await fetch(apiProxy + '?apicall=config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-PB-CSRF': getCsrfToken()},
      body: JSON.stringify({cfgkey: key, cfgval: value, secret: secretInput.checked})
    });
    const data = await resp.json();

    if (data.error) throw new Error(data.error);
    if (data.status !== 'ok') throw new Error('Unexpected response');
    window.onFetchSuccess?.();

    showStatus(statusArea, 'success', 'Added <strong>' + escapeHtml(key) + '</strong>. Refreshing page…');
    keyInput.value = '';
    valInput.value = '';
    secretInput.checked = false;

    // Reload to show the new key in the correct category
    setTimeout(() => location.reload(), 1000);
  } catch (err) {
    if (window.onFetchFailure?.()) return;
    showStatus(statusArea, 'error', 'Failed to add <strong>' + escapeHtml(key) + '</strong>: ' + escapeHtml(err.message));
  }
}

async function saveSecretFlag(checkbox, key) {
  // Flag-only update: POSTs {cfgkey, secret} with no cfgval, so the stored
  // value is untouched. The API redacts by flag OR name pattern; name-matched
  // keys render this checkbox disabled, so this only fires for flag-editable keys.
  const statusArea = document.getElementById('status-area');
  const wanted = checkbox.checked;
  checkbox.disabled = true;
  try {
    const resp = await fetch(apiProxy + '?apicall=config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-PB-CSRF': getCsrfToken()},
      body: JSON.stringify({cfgkey: key, secret: wanted})
    });
    const data = await resp.json();
    if (data.error) throw new Error(data.error);
    if (data.status !== 'ok') throw new Error('Unexpected response');
    window.onFetchSuccess?.();

    // Reflect the new classification in the value field's masking
    const input = document.querySelector('.config-input[data-key="' + CSS.escape(key) + '"]');
    if (input && input.tagName === 'INPUT' && (input.type === 'text' || input.type === 'password')) {
      input.type = (wanted && input.value !== '') ? 'password' : 'text';
      if (wanted) {
        input.onfocus = function() { this.type = 'text'; };
        input.onblur = function() { if (this.value === this.dataset.orig) this.type = 'password'; };
      } else {
        input.onfocus = null;
        input.onblur = null;
      }
    }
    showStatus(statusArea, 'success',
      '<strong>' + escapeHtml(key) + '</strong> is ' + (wanted ? 'now' : 'no longer') + ' marked secret.', 4000);
  } catch (err) {
    checkbox.checked = !wanted;  // revert on failure
    if (window.onFetchFailure?.()) { checkbox.disabled = false; return; }
    showStatus(statusArea, 'error', 'Failed to update secret flag for <strong>' + escapeHtml(key) + '</strong>: ' + escapeHtml(err.message));
  }
  checkbox.disabled = false;
}

function filterConfig() {
  const filter = document.getElementById('filter').value.toLowerCase();
  document.querySelectorAll('.config-row').forEach(row => {
    const key = row.dataset.key.toLowerCase();
    row.style.display = key.includes(filter) ? '' : 'none';
  });
  // Show/hide categories based on whether they have visible rows
  document.querySelectorAll('.config-category[data-category]').forEach(cat => {
    const visibleRows = cat.querySelectorAll('.config-row:not([style*="display: none"])');
    cat.style.display = visibleRows.length > 0 ? '' : 'none';
  });
}

// --- STATUS_METADATA structured editor ---

function addStatusRow() {
  const tbody = document.getElementById('status-rows');
  const tr = document.createElement('tr');
  tr.innerHTML = `
    <td class="col-name"><input type="text" value="" data-field="name" placeholder="StatusName"></td>
    <td class="col-emoji"><input type="text" value="" data-field="emoji"></td>
    <td class="col-text"><input type="text" value="" data-field="text"></td>
    <td class="col-order"><input type="number" value="50" data-field="order"></td>
    <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
  `;
  tbody.appendChild(tr);
}

function serializeStatusEditor() {
  const rows = document.querySelectorAll('#status-rows tr');
  const arr = [];
  rows.forEach(tr => {
    const name = tr.querySelector('[data-field="name"]').value.trim();
    if (!name) return;
    arr.push({
      name: name,
      emoji: tr.querySelector('[data-field="emoji"]').value,
      text: tr.querySelector('[data-field="text"]').value,
      order: parseInt(tr.querySelector('[data-field="order"]').value) || 50
    });
  });
  document.querySelector('.config-input[data-key="STATUS_METADATA"]').value = JSON.stringify(arr);
}

function revertStatusEditor() {
  const input = document.querySelector('.config-input[data-key="STATUS_METADATA"]');
  input.value = input.dataset.orig;
  const arr = JSON.parse(input.dataset.orig);
  const tbody = document.getElementById('status-rows');
  tbody.innerHTML = '';
  arr.forEach(s => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td class="col-name"><input type="text" value="${escapeAttr(s.name)}" data-field="name" readonly></td>
      <td class="col-emoji"><input type="text" value="${escapeAttr(s.emoji)}" data-field="emoji"></td>
      <td class="col-text"><input type="text" value="${escapeAttr(s.text)}" data-field="text"></td>
      <td class="col-order"><input type="number" value="${s.order}" data-field="order"></td>
      <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
    `;
    tbody.appendChild(tr);
  });
}

// --- METRICS_METADATA structured editor ---

function addMetricRow() {
  const tbody = document.getElementById('metrics-rows');
  const tr = document.createElement('tr');
  tr.innerHTML = `
    <td class="col-name"><input type="text" value="" data-field="key" placeholder="metric_name"></td>
    <td class="col-type">
      <select data-field="type">
        <option value="gauge">gauge</option>
        <option value="counter">counter</option>
      </select>
    </td>
    <td class="col-desc"><input type="text" value="" data-field="description" placeholder="Description of the metric"></td>
    <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
  `;
  tbody.appendChild(tr);
}

function serializeMetricsEditor() {
  const rows = document.querySelectorAll('#metrics-rows tr');
  const obj = {};
  rows.forEach(tr => {
    const key = tr.querySelector('[data-field="key"]').value.trim();
    if (!key) return;
    obj[key] = {
      type: tr.querySelector('[data-field="type"]').value,
      description: tr.querySelector('[data-field="description"]').value
    };
  });
  document.querySelector('.config-input[data-key="METRICS_METADATA"]').value = JSON.stringify(obj);
}

function revertMetricsEditor() {
  const input = document.querySelector('.config-input[data-key="METRICS_METADATA"]');
  input.value = input.dataset.orig;
  const obj = JSON.parse(input.dataset.orig);
  const tbody = document.getElementById('metrics-rows');
  tbody.innerHTML = '';
  Object.entries(obj).forEach(([key, m]) => {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td class="col-name"><input type="text" value="${escapeAttr(key)}" data-field="key"></td>
      <td class="col-type">
        <select data-field="type">
          <option value="gauge" ${m.type === 'gauge' ? 'selected' : ''}>gauge</option>
          <option value="counter" ${m.type === 'counter' ? 'selected' : ''}>counter</option>
        </select>
      </td>
      <td class="col-desc"><input type="text" value="${escapeAttr(m.description || '')}" data-field="description"></td>
      <td class="col-actions"><button class="btn-remove-row" title="Remove" onclick="this.closest('tr').remove()">×</button></td>
    `;
    tbody.appendChild(tr);
  });
}

async function buildSheetTemplate(btn, rebuild) {
  const statusArea = document.getElementById('status-area');
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Working…';
  try {
    const resp = await fetch(apiProxy + '?apicall=sheettemplate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-PB-CSRF': getCsrfToken()},
      body: JSON.stringify({rebuild: rebuild})
    });
    const data = await resp.json();
    if (data.error) throw new Error(data.error);
    if (data.status !== 'ok') throw new Error('Unexpected response');
    window.onFetchSuccess?.();
    const what = data.action === 'refreshed'
      ? 'Pushed the current script code to the tracked template'
      : 'Built a new tracked template';
    showStatus(statusArea, 'success', escapeHtml(what) + ' <strong>' + escapeHtml(data.template_id) +
      '</strong>. New puzzle sheets are copied from it.', 8000);
    const input = document.querySelector('.config-input[data-key="PUZZLE_SHEET_TEMPLATE_ID"]');
    if (input) { input.value = data.template_id; input.dataset.orig = data.template_id; }
    const scriptInput = document.querySelector('.config-input[data-key="PUZZLE_SHEET_TEMPLATE_SCRIPT_ID"]');
    if (scriptInput) { scriptInput.value = data.script_id; scriptInput.dataset.orig = data.script_id; }
    document.getElementById('sheet-template-current').textContent = data.template_id;
  } catch (err) {
    if (window.onFetchFailure?.()) return;
    showStatus(statusArea, 'error', 'Tracked template: ' + escapeHtml(err.message));
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

// Expose to inline onclick handlers (module scope is not global)
Object.assign(window, { dismissWarning, toggleCategory, setBool, saveConfig, toggleSecretTextarea, buildSheetTemplate,
  revertConfig, addNewConfig, saveSecretFlag, filterConfig, addStatusRow,
  serializeStatusEditor, revertStatusEditor, addMetricRow,
  serializeMetricsEditor, revertMetricsEditor });

</script>

</body>
</html>
