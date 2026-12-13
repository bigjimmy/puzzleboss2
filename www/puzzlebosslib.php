<?php
global $apiroot;

$yaml = yaml_parse_file('../puzzleboss.yaml');
$apiroot = $yaml['API']['APIURI'];
// Internal token for privileged API reads (unredacted /config).
// Env var wins over yaml; both are deploy-time channels.
$pbinternaltoken = getenv('INTERNAL_TOKEN') ?: ($yaml['API']['INTERNAL_TOKEN'] ?? '');
$phproot = "http://localhost:8080/puzzleboss/www/";

// The username this request acts for, sent to the API as X-Remote-User on
// every call. The API does not authenticate with it (identity is enforced
// here, in the PHP tier); it records it, so the activity log can say who
// changed a status or wrote a note instead of "system". It is the solver
// getauthenticatedsolver() resolved when that has run (which covers the dev
// ?assumedid= override), else the web server's REMOTE_USER. Anything that
// could not be a username is dropped, never sent as a header.
function pb_api_user() {
  $user = $GLOBALS['pb_api_user'] ?? ($_SERVER['REMOTE_USER'] ?? '');
  return preg_match('/^[A-Za-z0-9._@-]{1,100}$/', (string)$user) ? (string)$user : '';
}

function readapi($apicall) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

// Privileged read: attaches the internal token so the API returns config
// secrets unredacted. Callers MUST have already verified authorization
// (puzztech) — the token authenticates this server-side tier, not the end
// user. X-Remote-User is forwarded for the API's audit log only.
function readapi_internal($apicall) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "X-PB-Internal-Token: " . $GLOBALS['pbinternaltoken'],
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

// Privileged write/delete siblings of readapi_internal, for the
// admin_token_gated API endpoints (rbac, config writes, deleteuser,
// deletepuzzle, migrate, newusers). Same contract: callers MUST have
// already verified puzztech — the token authenticates this server-side
// tier, not the end user.
function postapi_internal($apicall, $data) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_POST, true);
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "Content-Type: application/json",
    "X-PB-Internal-Token: " . $GLOBALS['pbinternaltoken'],
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);
  curl_setopt($curl, CURLOPT_POSTFIELDS, json_encode($data));
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

function deleteapi_internal($apicall) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_CUSTOMREQUEST, "DELETE");
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "X-PB-Internal-Token: " . $GLOBALS['pbinternaltoken'],
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

// CSRF double-submit cookie. Readable by JS on purpose (httponly=false):
// fetch wrappers echo it back in the X-PB-CSRF header, and forms embed it
// via pb_csrf_field(). apicall.php and the form-POST pages verify it.
if (!isset($_COOKIE['pb_csrf']) && !headers_sent()) {
  $pb_csrf_new = bin2hex(random_bytes(32));
  setcookie('pb_csrf', $pb_csrf_new, [
    'path' => '/',
    'samesite' => 'Lax',
    'httponly' => false,
  ]);
  // Make it visible to this request too (forms rendered on first page load)
  $_COOKIE['pb_csrf'] = $pb_csrf_new;
}

// Hidden <input> echoing the CSRF cookie, for classic form-POST pages.
function pb_csrf_field() {
  $token = $_COOKIE['pb_csrf'] ?? '';
  return '<input type="hidden" name="csrf" value="' . htmlspecialchars($token) . '">';
}

// Verify the double-submit token on a form POST. Dies with a 403 on mismatch.
function pb_verify_csrf() {
  $cookie = $_COOKIE['pb_csrf'] ?? '';
  $posted = $_POST['csrf'] ?? '';
  if ($cookie === '' || $posted === '' || !hash_equals($cookie, $posted)) {
    http_response_code(403);
    exit_with_error_message(
      'Invalid or missing CSRF token. Reload the page and try again.'
    );
  }
}

// Lazily-loaded huntinfo (config + statuses + tags). Fetched at most once
// per request, and only by code that actually needs it — so apicall.php
// proxy hits that never touch config no longer trigger a /huntinfo call.
function gethuntinfo() {
  static $huntinfo = null;
  if ($huntinfo === null) {
    $huntinfo = readapi('/huntinfo');
  }
  return $huntinfo;
}

// Config-table values from huntinfo, as an object (lazy, cached).
function getpbconfig() {
  return (object) (gethuntinfo()->config ?? new stdClass());
}

function postapi($apicall, $data) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_POST, true);
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "Content-Type: application/json",
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);

  curl_setopt($curl, CURLOPT_POSTFIELDS, json_encode($data));
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

function deleteapi($apicall) {
  $url = $GLOBALS['apiroot'] . $apicall;
  $curl = curl_init($url);
  curl_setopt($curl, CURLOPT_URL, $url);
  curl_setopt($curl, CURLOPT_CUSTOMREQUEST, "DELETE");
  curl_setopt($curl, CURLOPT_RETURNTRANSFER, true);
  $headers = array(
    "Accept: application/json",
    "X-Remote-User: " . pb_api_user(),
  );
  curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);
  $resp = curl_exec($curl);
  curl_close($curl);
  return json_decode($resp);
}

function exit_with_error_message($error) {
  print <<<HTML
    <div class="error">
      <strong>ERROR:</strong>
      &nbsp;$error&nbsp;
      <a href="javascript:window.history.back();">Try again.</a>
    </div>
  </main></body></html>
HTML;
  exit(0);
}

function exit_with_api_error($obj) {
  exit_with_error_message(
    'Response from API is:<pre>'.htmlspecialchars(var_export($obj, true)).'</pre>'.
    'Contact @Puzztech on Discord for help.'
  );
}

function assert_api_success($responseobj) {
  if (!$responseobj) {
    exit_with_api_error($responseobj);
  }
  if (is_object($responseobj)) {
    $responseobj = json_decode(json_encode($responseobj), true);
  }
  if (!is_array($responseobj)) {
    exit_with_api_error($responseobj);
  }
  if (array_key_exists('error', $responseobj)) {
    exit_with_api_error($responseobj['error']);
  }
  if (!array_key_exists('status', $responseobj)) {
    exit_with_api_error($responseobj);
  }
  if ($responseobj['status'] !== 'ok') {
    exit_with_api_error($responseobj);
  }
}

function getuid($username) {
  // Use efficient byname lookup instead of fetching all solvers
  $result = readapi('/solvers/byname/' . urlencode($username));
  if (isset($result->solver) && isset($result->solver->id)) {
    return $result->solver->id;
  }
  return 0;
}


function getauthenticateduser() {
  $solver = getauthenticatedsolver();
  return $solver->id;
}

function getauthenticatedsolver() {
  // Returns the full solver object for the authenticated user
  // More efficient than getauthenticateduser() + separate /solvers/{id} call
  static $cached_solver = null;
  if ($cached_solver !== null) {
    return $cached_solver;
  }
  
  $username = "";
  $config = getpbconfig();
  $allow_override = ($config->ALLOW_USERNAME_OVERRIDE ?? 'false') === 'true';
  if (!isset($_SERVER['REMOTE_USER'])) {
    if ($allow_override) {
      $username = "testuser";
    }
    if ($allow_override && isset($_GET['assumedid'])) {
      $username = $_GET['assumedid'];
    }
    if ($username == "") {
      echo '<br>authenticated REMOTE_USER not provided<br>';
      echo '</body></html>';
      exit(2);
    }
  }
  else {
    $username = $_SERVER['REMOTE_USER'];
    // Only allow assumedid override when REMOTE_USER is also present and override is enabled
    if ($allow_override && isset($_GET['assumedid'])) {
      $username = $_GET['assumedid'];
    }
  }
  
  // Single API call to get full solver by name
  $result = readapi('/solvers/byname/' . urlencode($username));
  if (!isset($result->solver)) {
    http_response_code(403);
    die("No solver found for user $username. Check Solvers Database");
  }
  
  $debugging_usernames = explode(',', $config->debugging_usernames ?? '');
  if (in_array($username, $debugging_usernames)) {
    error_reporting(E_ALL);
    ini_set("display_errors", 1);
  }
  
  $cached_solver = $result->solver;
  // From here on, API calls made for this request carry this solver's name.
  $GLOBALS['pb_api_user'] = $cached_solver->name;
  return $cached_solver;
}

// A stored URI, escaped for an href attribute, or '#' unless it is http(s).
// htmlspecialchars alone still lets a javascript: URI through, and
// drive_uri / chat_channel_link / round_uri are writable by any solver.
function safe_href($uri) {
  if (!is_string($uri) || !preg_match('#^https?://#i', $uri)) {
    return '#';
  }
  return htmlspecialchars($uri);
}

// Mirrors pblib.py implementation
// TOOD: Stop doing this
function sanitize_string($str) {
  if (empty($str)) {
    return "";
  }
  // Remove control characters and characters problematic for URLs/filenames
  $sanitized = preg_replace('/[\x00-\x1F\x7F<>:"\/\\\\|?*]/', '', $str);
  // Trim whitespace
  return trim($sanitized);
}

function sanitize_puzzle_name($str) {
  if (empty($str)) {
    return "";
  }
  // Remove control characters, spaces, and characters problematic for URLs/filenames
  $sanitized = preg_replace('/[\x00-\x1F\x7F<>:"\/\\\\|?* ]/', '', $str);
  // Trim whitespace
  return trim($sanitized);
}

function idx($container, $key, $default=null) {
  if ($container == null) {
    return $default;
  }
  return isset($container[$key]) ? ($container[$key] ?? $default) : $default;
}

function checkpriv($priv, $uid) {
  static $cache = [];
  $key = $priv . ':' . $uid;
  if (isset($cache[$key])) {
    return $cache[$key];
  }
  try {
    $resp = readapi('/rbac/' . $priv . '/' . $uid);
  } catch (Exception $e) {
    exit_with_api_error($resp);
    throw $e;
  }
  // Cache all privs returned by the API (avoids extra round-trips)
  if (isset($resp->all_privs)) {
    foreach ($resp->all_privs as $p => $allowed) {
      $cache[$p . ':' . $uid] = $allowed;
    }
  }
  $cache[$key] = $resp->allowed;
  return $resp->allowed;
}

// Returns emoji or text representation for a puzzle status
function get_status_display($status, $use_text = false) {
  $huntinfo = gethuntinfo();

  if (isset($huntinfo->statuses) && is_array($huntinfo->statuses)) {
    foreach ($huntinfo->statuses as $s) {
      if (isset($s->name) && $s->name === $status) {
        if ($use_text && isset($s->text)) {
          return $s->text;
        } elseif (!$use_text && isset($s->emoji)) {
          return $s->emoji;
        }
      }
    }
  }

  // Fallback for unknown status
  return $use_text ? substr($status, 0, 1) : '❓';
}

// Generates the navigation bar HTML
// $current_page: one of 'index', 'status', 'puzzbot', 'pbtools', 'admin', or null
function render_navbar($current_page = null) {
  $uid = getauthenticateduser();
  $has_puzztech = checkpriv("puzztech", $uid);

  $pages = [
    'index' => ['href' => './index.php', 'label' => 'Main Dashboard'],
    'status' => ['href' => './status.php', 'label' => 'Status Overview'],
    'puzzbot' => ['href' => './puzzbot.php', 'label' => 'PuzzBot'],
    'pbtools' => ['href' => './pbtools.php', 'label' => 'PB Tools'],
    'wiki' => ['href' => '../', 'label' => 'Wiki', 'target' => '_blank'],
    'old' => ['href' => './old.php', 'label' => 'Old UI'],
    'admin' => ['href' => './admin.php', 'label' => 'Admin'],
  ];

  // A test deployment says so on every page (ENVIRONMENT_BANNER on the
  // container, passed through Apache by the production entrypoint).
  $banner = $_SERVER['PB_ENVIRONMENT_BANNER'] ?? '';
  $html = $banner !== '' ? '<div class="environment-banner">' . htmlspecialchars($banner) . "</div>\n" : '';
  $html .= '<div class="nav-links">' . "\n";

  foreach ($pages as $key => $page) {
    $class = '';
    $target = '';

    // Determine if this is the current page
    if ($key === $current_page) {
      $class = ' class="current"';
    }
    // Disable admin link if user doesn't have puzztech privilege
    elseif ($key === 'admin' && !$has_puzztech) {
      $class = ' class="disabled"';
    }

    // Add target for external links
    if (isset($page['target'])) {
      $target = ' target="' . $page['target'] . '"';
    }

    $html .= '  <a href="' . $page['href'] . '"' . $target . $class . '>' . $page['label'] . '</a>' . "\n";
  }

  $html .= '</div>';

  return $html;
}

?>
