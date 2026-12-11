<?php require_once('puzzlebosslib.php'); // set pb_csrf cookie before any output ?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Config Updated</title>
  <script src="./theme.js"></script>
  <link rel="stylesheet" href="./pb-ui.css">
</head>
<body class="form-page">
<main>
<?php

require_once('puzzlebosslib.php');

  // Config writes are puzztech-only (same gate as config.php and the
  // apicall.php proxy — this page POSTs to the API directly, so it must
  // enforce the priv itself).
  $uid = getauthenticateduser();
  if (!checkpriv("puzztech", $uid)) {
    http_response_code(403);
    exit('Access denied: config changes require the puzztech role.');
  }

  pb_verify_csrf();

  $configval = $_POST['configval'];
  $key = $_POST['key'];
  $key_html = htmlspecialchars($key);
  $configval_html = htmlspecialchars($configval);

  print <<<HTML

Setting config key $key_html to:<br>
<table class="registration">
<tr><td>$key_html</td><td>$configval_html</td></tr>
</table>
HTML;

  $apiurl = "/config";
  $data = array('cfgkey' => $key, 'cfgval' => $configval);
  try {
    $responseobj = postapi_internal($apiurl, $data);
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);

  echo '<br><div class="success">';
  echo 'OK. config ' . $key_html . ' is now set to: ' . $configval_html;
  echo '</div>';
  echo '<div class="info-callout">';
  echo '<h3>ℹ️ Automatic Config Refresh</h3>';
  echo '<p>Configuration changes take effect automatically within <strong>30 seconds</strong> across all API workers and the BigJimmyBot. No manual refresh or restart is required.</p>';
  echo '</div>';
  echo '<br>';
  echo '<a href="admin.php">Back to Admin</a>';
  echo '<br><hr>';

?>

</main>

<footer><br><hr><br><a href="index.php">Puzzleboss Home</a></footer>
</body>
</html>
