<?php
require('puzzlebosslib.php');

$config = getpbconfig();
$bookmarkuri = $config->bookmarklet_js ?? '';
$pbroot = $config->BIN_URI ?? '';

// Replace placeholder with actual BIN_URI (supports both <<>> and <<<PBROOTURI>>> formats)
$bookmarkuri = trim(str_replace(['<<<PBROOTURI>>>', '<<>>'], [$pbroot, $pbroot], $bookmarkuri));

?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Puzzleboss-only Tools</title>
  <script src="./theme.js"></script>
  <link rel="stylesheet" href="./pb-ui.css">
  <script src="./vue.global.prod.js"></script>
</head>
<body class="app-page">
<div id="app">
<div class="status-header">
  <h1>Puzzleboss-only Admin Tools</h1>
</div>

<?= render_navbar('pbtools') ?>

<div class="info-box">
  <div class="info-box-header">
    <h3><a href="./activity.php">Activity Log →</a></h3>
  </div>
</div>

<div class="info-box">
  <div class="info-box-header" @click="showBookmarklet = !showBookmarklet">
    <span class="collapse-icon" :class="{ collapsed: !showBookmarklet }">▼</span>
    <h3>New Puzzle / Check for Puzzles Bookmarklet</h3>
  </div>
  <div class="info-box-content" v-show="showBookmarklet">
A major timesaver for Puzzlebosses, this bookmarklet works in two ways:
<ul>
  <li>On a puzzle page, click it to create a new puzzle</li>
  <li>On the List of Puzzles page (<tt>/puzzles</tt>), click it to check if PB is missing anything.</li>
</ul>
<table class="table-cols-35-65 table-wide">
  <tr>
    <td>Drag this link to your bookmarks:</td>
    <td><a href="<?= $bookmarkuri ?>">Add to Puzzboss</a></td>
  </tr>
  <tr>
    <td>Or alternatively, copy the following into a new bookmark:</td>
    <td>
      <div class="code-block">
        <code><?= $bookmarkuri ?></code>
      </div>
    </td>
  </tr>
</table>
  </div>
</div>

<div class="info-box">
  <div class="info-box-header" @click="showAddPuzzle = !showAddPuzzle">
    <span class="collapse-icon" :class="{ collapsed: !showAddPuzzle }">▼</span>
    <h3>Add New Puzzle</h3>
  </div>
  <div class="info-box-content" v-show="showAddPuzzle">
    <strong><a href="addpuzzle.php" target="_blank">Page to add new puzzles</a></strong>
  </div>
</div>

<div class="info-box">
  <div class="info-box-header" @click="showAddRound = !showAddRound">
    <span class="collapse-icon" :class="{ collapsed: !showAddRound }">▼</span>
    <h3>Add New Round</h3>
  </div>
  <div class="info-box-content" v-show="showAddRound">
<p>
  <strong>No longer necessary!</strong>
  If you use the bookmarklet above on a puzzle in a new round,
  you can create new rounds
  <a href="addpuzzle.php" target="_blank">on the new puzzle page</a>.
</p>
<table class="table-cols-65-35">
  <tr>
    <td>To add a new round (enter round name):</td>
    <td>
      <form action="addround.php" method="post" class="inline-form">
        <?= pb_csrf_field() ?>
        <input type="text" name="name">
        <input type="submit" name="submit" value="Add Round">
      </form>
    </td>
  </tr>
</table>
  </div>
</div>

<div class="info-box">
  <div class="info-box-header" @click="showSolverAssignment = !showSolverAssignment">
    <span class="collapse-icon" :class="{ collapsed: !showSolverAssignment }">▼</span>
    <h3>Solver Assignment</h3>
  </div>
  <div class="info-box-content" v-show="showSolverAssignment">
<table class="table-cols-65-35">
  <tr>
    <td>To manually edit a solver's current puzzle assignment (enter username):</td>
    <td>
      <form action="editsolver.php" method="get" class="inline-form">
        <input type="text" name="assumedid">
        <input type="submit" name="ok" value="Edit Solver">
      </form>
    </td>
  </tr>
</table>
  </div>
</div>

<div class="info-box" id="puzzleboss-team">
  <div class="info-box-header" @click="showTeam = !showTeam">
    <span class="collapse-icon" :class="{ collapsed: !showTeam }">▼</span>
    <h3>Puzzleboss Team</h3>
  </div>
  <div class="info-box-content" v-show="showTeam">
<?php
// The puzzleboss role manages itself: anyone who holds it (or puzztech) may
// give it to, or take it from, another solver. Nothing else is granted here;
// puzztech is still handed out only on the puzztech Accounts page. The check
// is made HERE, before postapi_internal attaches the server token.
$team_uid = getauthenticateduser();
$team_can_manage = checkpriv("puzzleboss", $team_uid) || checkpriv("puzztech", $team_uid);

if (isset($_POST['pbteam_add']) || isset($_POST['pbteam_remove'])) {
  pb_verify_csrf();
  if (!$team_can_manage) {
    http_response_code(403);
    echo '<div class="error">❌ Only a puzzleboss or puzztech can change the puzzleboss team.</div>';
  } else {
    $adding = isset($_POST['pbteam_add']);
    $target_name = trim($_POST['pbteam_name'] ?? '');
    $target_uid = $target_name === '' ? 0 : (int)getuid($target_name);
    if (!$target_uid) {
      echo '<div class="error">❌ No solver named "' . htmlentities($target_name) . '".</div>';
    } elseif (!$adding && $target_uid === (int)$team_uid) {
      echo '<div class="error">❌ You cannot remove yourself; ask another puzzleboss.</div>';
    } else {
      try {
        $responseobj = postapi_internal('/rbac/puzzleboss/' . $target_uid, array('allowed' => $adding ? 'YES' : 'NO'));
        if ($responseobj && isset($responseobj->status) && $responseobj->status == 'ok') {
          echo '<div class="success">✅ ' . htmlentities($target_name) . ($adding ? ' is now a puzzleboss.' : ' is no longer a puzzleboss.') . '</div>';
        } else {
          $error_msg = $responseobj && isset($responseobj->error) ? $responseobj->error : 'Unknown error';
          echo '<div class="error">❌ Failed to update: ' . htmlentities($error_msg) . '</div>';
        }
      } catch (Exception $e) {
        echo '<div class="error">❌ Error: ' . htmlentities($e->getMessage()) . '</div>';
      }
    }
  }
}

$team_members = array();
$team_solver_names = array();
try {
  $team_solvers = readapi('/solvers')->solvers ?? array();
  $team_by_id = array();
  foreach ($team_solvers as $ts) {
    $team_by_id[$ts->id] = $ts;
    $team_solver_names[] = $ts->name;
  }
  foreach ((readapi('/privs')->privs ?? array()) as $row) {
    if (($row->puzzleboss ?? 'NO') === 'YES' && isset($team_by_id[$row->uid])) {
      $team_members[] = $team_by_id[$row->uid];
    }
  }
  usort($team_members, function ($a, $b) { return strcasecmp($a->name, $b->name); });
  sort($team_solver_names, SORT_FLAG_CASE | SORT_STRING);
} catch (Exception $e) {
  echo '<div class="error">Failed to fetch the puzzleboss team: ' . htmlentities($e->getMessage()) . '</div>';
}
?>
<p>People with the <strong>puzzleboss</strong> role can run the hint queue and use the board's admin controls.
<?php if ($team_can_manage): ?>
Any puzzleboss can add or remove another.
<?php else: ?>
Ask any of them to add you.
<?php endif; ?>
</p>

<?php if ($team_can_manage): ?>
<table class="table-cols-65-35">
  <tr>
    <td>Make someone a puzzleboss (username):</td>
    <td>
      <form action="pbtools.php#puzzleboss-team" method="post" class="inline-form">
        <?= pb_csrf_field() ?>
        <input type="text" name="pbteam_name" list="pbteam-solvers" autocomplete="off" required>
        <datalist id="pbteam-solvers">
          <?php foreach ($team_solver_names as $n): ?><option value="<?= htmlentities($n) ?>"></option>
          <?php endforeach; ?>
        </datalist>
        <input type="submit" name="pbteam_add" value="Add">
      </form>
    </td>
  </tr>
</table>
<br>
<?php endif; ?>

<?php if (count($team_members) > 0): ?>
<table id="pbteam-table">
  <tr>
    <th>Username</th>
    <th>Name</th>
    <?php if ($team_can_manage): ?><th>Action</th><?php endif; ?>
  </tr>
  <?php foreach ($team_members as $member): ?>
  <tr>
    <td><?= htmlentities($member->name) ?></td>
    <td><?= htmlentities($member->fullname ?? '') ?></td>
    <?php if ($team_can_manage): ?>
    <td>
      <?php if ((int)$member->id !== (int)$team_uid): ?>
      <form action="pbtools.php#puzzleboss-team" method="post" class="inline-form">
        <?= pb_csrf_field() ?>
        <input type="hidden" name="pbteam_name" value="<?= htmlentities($member->name) ?>">
        <input type="submit" name="pbteam_remove" value="Remove" class="btn-danger-light">
      </form>
      <?php else: ?>
      <span class="text-muted">you</span>
      <?php endif; ?>
    </td>
    <?php endif; ?>
  </tr>
  <?php endforeach; ?>
</table>
<?php else: ?>
<p><em>Nobody has the puzzleboss role yet.</em></p>
<?php endif; ?>
  </div>
</div>

<div class="info-box">
  <div class="info-box-header" @click="showTagManagement = !showTagManagement">
    <span class="collapse-icon" :class="{ collapsed: !showTagManagement }">▼</span>
    <h3>Tag Management</h3>
  </div>
  <div class="info-box-content" v-show="showTagManagement">
<?php
// Handle tag creation
if (isset($_POST['create_tag']) && !empty($_POST['new_tag_name'])) {
  pb_verify_csrf();
  $new_tag_name = trim($_POST['new_tag_name']);
  try {
    $responseobj = postapi('/tags', array('name' => $new_tag_name));
    if ($responseobj && $responseobj->status == 'ok') {
      echo '<div class="success">✅ Tag "' . htmlentities($responseobj->tag->name) . '" created (ID: ' . $responseobj->tag->id . ').</div>';
    } else {
      $error_msg = $responseobj && isset($responseobj->error) ? $responseobj->error : 'Unknown error';
      echo '<div class="error">❌ Failed to create tag: ' . htmlentities($error_msg) . '</div>';
    }
  } catch (Exception $e) {
    echo '<div class="error">❌ Error: ' . htmlentities($e->getMessage()) . '</div>';
  }
}

// Handle tag deletion
if (isset($_POST['delete_tag']) && !empty($_POST['tag_to_delete'])) {
  pb_verify_csrf();
  $tag_to_delete = $_POST['tag_to_delete'];
  try {
    $ch = curl_init();
    curl_setopt($ch, CURLOPT_URL, $GLOBALS['apiroot'] . '/tags/' . urlencode($tag_to_delete));
    curl_setopt($ch, CURLOPT_CUSTOMREQUEST, 'DELETE');
    curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);
    $response = curl_exec($ch);
    $http_code = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);
    
    $result = json_decode($response);
    if ($http_code == 200 && $result && $result->status == 'ok') {
      echo '<div class="success">✅ Tag "' . htmlentities($tag_to_delete) . '" deleted. Removed from ' . $result->puzzles_updated . ' puzzle(s).</div>';
    } else {
      $error_msg = $result && $result->error ? $result->error : 'Unknown error';
      echo '<div class="error">❌ Failed to delete tag: ' . htmlentities($error_msg) . '</div>';
    }
  } catch (Exception $e) {
    echo '<div class="error">❌ Error: ' . htmlentities($e->getMessage()) . '</div>';
  }
}

// Fetch all tags
$alltags = array();
try {
  $tagsobj = readapi('/tags');
  $alltags = isset($tagsobj->tags) ? $tagsobj->tags : array();
} catch (Exception $e) {
  echo '<div class="error">Failed to fetch tags: ' . htmlentities($e->getMessage()) . '</div>';
}
?>

<p><a href="search.php">Search Puzzles by Tag</a></p>

<table class="table-cols-65-35">
  <tr>
    <td>Create a new tag:</td>
    <td>
      <form action="pbtools.php" method="post" class="inline-form">
        <?= pb_csrf_field() ?>
        <input type="text" name="new_tag_name" placeholder="tag-name" pattern="[a-zA-Z0-9_-]+" title="Alphanumeric, hyphens, and underscores only" required>
        <input type="submit" name="create_tag" value="Create Tag">
      </form>
    </td>
  </tr>
</table>
<small><em>Tag names can only contain letters, numbers, hyphens, and underscores. Will be converted to lowercase.</em></small>
<br><br>

<?php if (count($alltags) > 0): ?>
<strong>Existing Tags:</strong>
<table>
  <tr>
    <th>Tag Name</th>
    <th>ID</th>
    <th>Action</th>
  </tr>
  <?php foreach ($alltags as $tag): ?>
  <tr>
    <td><?= htmlentities($tag->name) ?></td>
    <td><?= $tag->id ?></td>
    <td>
      <form action="pbtools.php" method="post" class="inline-form" onsubmit="return confirm('Are you sure you want to delete tag \'<?= htmlentities($tag->name) ?>\'? This will remove it from all puzzles.');">
        <?= pb_csrf_field() ?>
        <input type="hidden" name="tag_to_delete" value="<?= htmlentities($tag->name) ?>">
        <input type="submit" name="delete_tag" value="Delete" class="btn-danger">
      </form>
    </td>
  </tr>
  <?php endforeach; ?>
</table>
<?php else: ?>
<p><em>No tags defined in the system yet.</em></p>
<?php endif; ?>
  </div>
</div>

</div>

<script>
const { createApp } = Vue;

createApp({
  data() {
    return {
      showBookmarklet: true,
      showAddPuzzle: true,
      showAddRound: true,
      showSolverAssignment: true,
      showTagManagement: true,
      showTeam: true
    }
  }
}).mount('#app');
</script>
</body>
</html>
