<?php require_once('puzzlebosslib.php'); // set pb_csrf cookie before any output ?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Add Round</title>
  <script src="./theme.js"></script>
  <link rel="stylesheet" href="./pb-ui.css">
</head>
<body class="form-page">
<main>
<?php

require_once('puzzlebosslib.php');

if (isset($_POST['submit'])) {
  pb_verify_csrf();
  $name = $_POST['name'];
  $name_html = htmlspecialchars($name);

  print <<<HTML
Attempting to add round.<br>
<table class="registration">
<tr><td>name:</td><td>$name_html</td></tr>
</table>
HTML;

  try {
    $resp = postapi("/rounds", array('name' => $name));
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($resp);
  $round_name = $resp->round->name;
  echo '<div class="success">Round <tt>'.htmlspecialchars($round_name).'</tt> created!';
  echo '<pre>'.htmlspecialchars(var_export($resp, true)).'</pre></div>';
  echo '<a href="javascript:window.history.back();">Go back</a>';
  echo '<br><hr>';
}

?>

<h3>Add New Round</h3>
<p>
  <strong>No longer necessary!</strong>
  If you use the bookmarklet above on a puzzle in a new round,
  you can create new rounds
  <a href="addpuzzle.php">on the new puzzle page</a>.
</p>
<table border="2" cellpadding="3">
  <tr>
    <td>To add a new round (enter round name):</td>
    <td valign="middle">
      <form action="addround.php" method="post">
        <?= pb_csrf_field() ?>
        <input type="text" name="name">
        <input type="submit" name="submit" value="Add Round">
      </form>
    </td>
  </tr>
</table>
</main>

<footer><br><hr><br><a href="index.php">Puzzleboss Home</a></footer>
</body>
</html>
