<?php require_once('puzzlebosslib.php'); // set pb_csrf cookie before any output ?>
<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Edit Puzzle</title>
  <meta http-equiv="cache-control" content="max-age=0" />
  <meta http-equiv="cache-control" content="no-cache" />
  <meta http-equiv="expires" content="0" />
  <meta http-equiv="expires" content="Tue, 01 Jan 1980 1:00:00 GMT" />
  <meta http-equiv="pragma" content="no-cache" />
  <script src="./theme.js"></script>
  <link rel="stylesheet" href="./pb-ui.css">
  <script src="./vue.global.prod.js"></script>
</head>
<body class="app-page">
<?php
require_once('puzzlebosslib.php');

function startuseronpuzzle($id, $puzz) {
  try {
    $responseobj = postapi(
      "/solvers/" . $id . "/puzz",
      array('puzz' => $puzz),
    );
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);
  echo '<div class="success">OK.  Solver '.$id.' reassigned.</div>';
}

function updatepuzzlepart($id, $part, $value) {
  try {
    // Clearing an answer un-solves the puzzle: puzztech only.
    if ($part === 'answer' && trim((string)$value) === '' && !checkpriv("puzztech", getauthenticateduser())) {
      throw new Exception('Only puzztech can un-solve a puzzle');
    }
    $responseobj = postapi(
      "/puzzles/" . $id . "/" . $part,
      array($part => $value),
    );
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);
  echo '<div class="success">OK.  Puzzle Part '.$part.' Updated.</div>';
}

function updateroundpart($id, $part, $value) {
  try {
    $responseobj = postapi(
      "/rounds/" . $id . "/" . $part,
      array($part => $value),
    );
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);
  echo '<div class="success">OK.  Round Part '.$part.' Updated.</div>';
}

function addtagtopuzzle($puzzid, $tagname) {
  try {
    $responseobj = postapi(
      "/puzzles/" . $puzzid . "/tags",
      array('tags' => array('add' => $tagname)),
    );
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);
  echo '<div class="success">OK.  Tag "'.$tagname.'" added to puzzle.</div>';
}

function removetagfrompuzzle($puzzid, $tagname) {
  try {
    $responseobj = postapi(
      "/puzzles/" . $puzzid . "/tags",
      array('tags' => array('remove' => $tagname)),
    );
  } catch (Exception $e) {
    exit_with_api_error($e);
    throw $e;
  }
  assert_api_success($responseobj);
  echo '<div class="success">OK.  Tag "'.$tagname.'" removed from puzzle.</div>';
}

if (isset($_POST['submit'])) {
  pb_verify_csrf();
  if (!isset($_POST['uid'])) {
    exit_with_error_message('No Authenticated User ID Found in Request');
  }

  if (!isset($_POST['pid'])) {
    exit_with_error_message('No puzz ID Found in Request');
  }
  if ($_POST['pid'] == "") {
    exit_with_error_message('No puzz ID Found in Request');
  }

  $whatdo = "";

  if (isset($_POST['startwork'])) {
    $whatdo = "startwork";
  }

  if (isset($_POST['stopwork'])) {
    $whatdo = "stopwork";
  }

  if (isset($_POST['partupdate'])) {
    $whatdo = "partupdate";
    if (!isset($_POST['part']) || !isset($_POST['value'])) {
      exit_with_error_message(
        'Part name to update, or value to set it to not specified',
      );
    }
  }

  if (isset($_POST['addtag'])) {
    $whatdo = "addtag";
  }

  if (isset($_POST['removetag'])) {
    $whatdo = "removetag";
  }

  if (isset($_POST['newtag'])) {
    $whatdo = "newtag";
  }

  $id = $_POST['uid'];
  $puzz = $_POST['pid'];

  echo '<div class="info-box"><div class="info-box-content">';
  echo 'Attempting to change puzz ' . $whatdo . '<br>';
  switch ($whatdo) {
    case "startwork":
      startuseronpuzzle($id, $puzz);
      break;
    case "stopwork":
      startuseronpuzzle($id, "");
      break;
    case "partupdate":
      updatepuzzlepart($puzz, $_POST['part'], $_POST['value']);
      break;
    case "addtag":
      addtagtopuzzle($puzz, $_POST['tagname']);
      break;
    case "removetag":
      removetagfrompuzzle($puzz, $_POST['tagname']);
      break;
    case "newtag":
      if (!empty(trim($_POST['newtagname']))) {
        addtagtopuzzle($puzz, trim($_POST['newtagname']));
      }
      break;
  }
  echo '</div></div>';
}

// Make sure puzzle id is supplied
if (!isset($_GET['pid'])) {
  exit_with_error_message('No Puzzle ID provided to script!');
}

// Check for authenticated user
$puzzid = $_GET['pid'];
$userobj = getauthenticatedsolver();  // Returns full solver object
$userid = $userobj->id;
$username = $userobj->name;

// Get puzzle data (includes lastact)
// huntinfo (config, statuses, tags) is fetched lazily via gethuntinfo()
$huntinfo = gethuntinfo();
$puzzleobj = readapi('/puzzles/' . $puzzid);
$puzname = $puzzleobj->puzzle->name;

// Fetch pending hints for this puzzle
$allhints = array();
$puzzleHints = array();
try {
    $hintsobj = readapi('/hints');
    $allhints = isset($hintsobj->hints) ? $hintsobj->hints : array();
    $puzzleHints = array_filter($allhints, function($h) use ($puzzid) {
        return $h->puzzle_id == $puzzid;
    });
    $puzzleHints = array_values($puzzleHints); // re-index
} catch (Exception $e) {
    // Hints fetch failed silently — section will show "no pending hints"
}

// Calculate time since last activity (now included in puzzle response)
$lastActDisplay = 'N/A';
if (isset($puzzleobj->lastact->time)) {
  $lastActTime = strtotime($puzzleobj->lastact->time);
  $now = time();
  $diff = $now - $lastActTime;

  // Format time ago
  $timeAgo = 'just now';
  if ($diff >= 0) {
    $hours = floor($diff / 3600);
    $minutes = floor(($diff % 3600) / 60);
    $seconds = $diff % 60;
    $timeAgo = sprintf('%dh %dm %ds ago', $hours, $minutes, $seconds);
  }

  // Get activity type with friendly name
  $actType = $puzzleobj->lastact->type ?? 'unknown';
  $actTypeDisplay = [
    'revise' => '📝 Sheet edit',
    'comment' => '📋 Puzzle info change',
    'interact' => '🔄 Puzzleboss change',
    'solve' => '✅ Solve',
    'create' => '🆕 Created',
    'open' => '📂 Opened',
  ][$actType] ?? $actType;

  // Get solver name from solver_id (100 = system/API changes, skip "by" part)
  $solverName = null;
  if (isset($puzzleobj->lastact->solver_id) && $puzzleobj->lastact->solver_id != 100) {
    try {
      $solverInfo = readapi('/solvers/' . $puzzleobj->lastact->solver_id);
      $solverName = $solverInfo->solver->name ?? null;
    } catch (Exception $e) {
      $solverName = 'solver #' . $puzzleobj->lastact->solver_id;
    }
  }

  // Build display string (omit "by" part for system/API changes)
  if ($solverName) {
    $lastActDisplay = sprintf('%s by <b>%s</b> (%s)', $actTypeDisplay, htmlentities($solverName), $timeAgo);
  } else {
    $lastActDisplay = sprintf('%s (%s)', $actTypeDisplay, $timeAgo);
  }
}
?>

<div id="app">
<div class="status-header">
  <h1>Edit Puzzle: <?= htmlentities($puzname) ?></h1>
</div>

<?= render_navbar('editpuzzle') ?>

<!-- Box 1: User Info and Read-Only Puzzle Info -->
<div class="info-box">
  <div class="info-box-header" @click="showInfo = !showInfo">
    <span class="collapse-icon" :class="{ collapsed: !showInfo }">▼</span>
    <h3>Puzzle Information</h3>
  </div>
  <div class="info-box-content" v-show="showInfo">
    <p><strong>You are:</strong> <?= htmlentities($username) ?></p>
    <table class="info-table">
      <thead>
        <tr><th>Field</th><th>Value</th></tr>
      </thead>
      <tbody>
        <tr><td>Puzzle Name</td><td><?= htmlentities($puzname) ?></td></tr>
        <tr><td>Round</td><td><?= htmlentities($puzzleobj->puzzle->roundname) ?></td></tr>
        <tr><td>Puzzle Link</td><td><?php if (!empty($puzzleobj->puzzle->puzzle_uri)): ?><a href="<?= safe_href($puzzleobj->puzzle->puzzle_uri) ?>" target="_blank" rel="noopener"><?= htmlentities($puzzleobj->puzzle->puzzle_uri) ?></a><?php endif; ?></td></tr>
        <tr><td>Status</td><td><?= htmlentities($puzzleobj->puzzle->status) ?></td></tr>
        <tr><td>Answer</td><td><?= htmlentities($puzzleobj->puzzle->answer ?? '') ?></td></tr>
        <tr><td>Location</td><td><?= htmlentities($puzzleobj->puzzle->xyzloc ?? '') ?></td></tr>
        <tr><td>Cur. Solvers</td><td><?= htmlentities($puzzleobj->puzzle->cursolvers ?? '') ?></td></tr>
        <tr><td>All Solvers</td><td><?= htmlentities($puzzleobj->puzzle->solvers ?? '') ?></td></tr>
        <tr><td>Comments</td><td><?= htmlentities($puzzleobj->puzzle->comments ?? '') ?></td></tr>
        <tr><td>Meta For Round</td><td><?= $puzzleobj->puzzle->ismeta ? "Yes" : "No" ?></td></tr>
        <tr><td>Sheet Count</td><td><?= $puzzleobj->puzzle->sheetcount ?? 'N/A' ?></td></tr>
        <tr><td>Last Activity</td><td><?= $lastActDisplay ?></td></tr>
        <tr><td>Tags</td><td><?= htmlentities($puzzleobj->puzzle->tags ?? 'none') ?></td></tr>
      </tbody>
    </table>
  </div>
</div>

<!-- Box 2: Work Assignment and Puzzle Editing -->
<div class="info-box">
  <div class="info-box-header" @click="showEdit = !showEdit">
    <span class="collapse-icon" :class="{ collapsed: !showEdit }">▼</span>
    <h3>Edit Puzzle</h3>
  </div>
  <div class="info-box-content" v-show="showEdit">
    <!-- Solver Assignment -->
    <?php if ($userobj->puzz != $puzname): ?>
      <p>You are not marked as working on this puzzle. Would you like to be?</p>
      <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post">
        <input type="hidden" name="startwork" value="yes">
        <input type="hidden" name="pid" value="<?= $puzzid ?>">
        <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
        <input type="submit" name="submit" value="Start Working On This Puzzle">
      </form>
    <?php else: ?>
      <p>You are marked as currently working on this puzzle. Would you like to stop?</p>
      <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post">
        <input type="hidden" name="stopwork" value="yes">
        <input type="hidden" name="pid" value="<?= $puzzid ?>">
        <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
        <input type="submit" name="submit" value="Stop Working On This Puzzle">
      </form>
    <?php endif; ?>

    <br>

    <!-- Edit Table -->
    <table class="edit-table">
      <thead>
        <tr><th>Field</th><th>New Value</th><th>Action</th></tr>
      </thead>
      <tbody>

      <!-- Change puzzle name -->
      <tr>
        <td>Puzzle Name</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="name">
            <input type="text" required minlength="1" name="value" value="<?= htmlentities($puzname) ?>">
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Change puzzle link -->
      <tr>
        <td>Puzzle Link</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="puzzle_uri">
            <input type="url" required name="value" value="<?= htmlentities($puzzleobj->puzzle->puzzle_uri ?? '') ?>">
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Change round -->
      <?php
      try {
        $roundsobj = readapi('/rounds');
        $allrounds = $roundsobj->rounds;
      } catch (Exception $e) {
        $allrounds = array();
      }
      ?>
      <tr>
        <td>Round</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="round_id">
            <select id="round_id" name="value" required>
              <option disabled selected value>-- select new round --</option>
              <?php foreach ($allrounds as $round): ?>
                <?php $selected = ($round->id == $puzzleobj->puzzle->round_id) ? ' selected' : ''; ?>
                <option value="<?= $round->id ?>"<?= $selected ?>><?= htmlentities($round->name) ?></option>
              <?php endforeach; ?>
            </select>
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Enter answer -->
      <?php
      $answer = $puzzleobj->puzzle->answer;
      if (isset($_GET['answer'])) {
        $answer = $_GET['answer'];
      }
      ?>
      <tr>
        <td>Answer</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="answer">
            <input type="text" required minlength="1" name="value" value="<?= htmlentities($answer ?? '') ?>">
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Enter location -->
      <tr>
        <td>Location</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="xyzloc">
            <input type="text" name="value" value="<?= htmlentities($puzzleobj->puzzle->xyzloc ?? '') ?>">
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Enter Comments -->
      <tr>
        <td>Comments</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="comments">
            <input type="text" name="value" value="<?= htmlentities($puzzleobj->puzzle->comments ?? '') ?>">
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Change Status -->
      <?php
      $excluded_statuses = ['Solved'];
      $allstatuses = isset($huntinfo->statuses) ? $huntinfo->statuses : array();
      ?>
      <tr>
        <td>Status</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="status">
            <select id="value" name="value" required>
              <option disabled selected value>-- select --</option>
              <?php foreach ($allstatuses as $statusobj): ?>
                <?php if (!in_array($statusobj->name, $excluded_statuses)): ?>
                  <option value="<?= htmlentities($statusobj->name) ?>"><?= htmlentities($statusobj->name) ?></option>
                <?php endif; ?>
              <?php endforeach; ?>
            </select>
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      <!-- Meta Assignment -->
      <?php $ismeta = $puzzleobj->puzzle->ismeta; ?>
      <tr>
        <td>Meta For Round</td>
        <td colspan="2">
          <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
            <input type="hidden" name="partupdate" value="yes">
            <input type="hidden" name="pid" value="<?= $puzzid ?>">
            <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
            <input type="hidden" name="part" value="ismeta">
            <select id="ismeta" name="value">
              <option value="0"<?= $ismeta ? '' : ' selected' ?>>No</option>
              <option value="1"<?= $ismeta ? ' selected' : '' ?>>Yes</option>
            </select>
            <input type="submit" name="submit" value="Update">
          </form>
        </td>
      </tr>

      </tbody>
    </table>
  </div>
</div>

<!-- Box 3: Tag Management -->
<div class="info-box">
  <div class="info-box-header" @click="showTags = !showTags">
    <span class="collapse-icon" :class="{ collapsed: !showTags }">▼</span>
    <h3>Tag Management</h3>
  </div>
  <div class="info-box-content" v-show="showTags">
    <?php
    // Use tags from huntinfo
    $alltags = isset($huntinfo->tags) ? $huntinfo->tags : array();

    // Get current puzzle tags as array
    $currentTagsStr = $puzzleobj->puzzle->tags ?? '';
    $currentTags = $currentTagsStr ? array_map('trim', explode(',', $currentTagsStr)) : array();
    ?>

    <table>
      <thead>
        <tr><th>Tag</th><th>Status</th><th>Action</th></tr>
      </thead>
      <tbody>
      <?php if (count($alltags) > 0): ?>
        <?php foreach ($alltags as $tag): ?>
          <?php
          $tagname = $tag->name;
          $isAssigned = in_array($tagname, $currentTags);
          ?>
          <tr>
            <td><?= htmlentities($tagname) ?></td>
            <td><?= $isAssigned ? '✅ Assigned' : '—' ?></td>
            <td>
              <?php if ($isAssigned): ?>
                <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
                  <input type="hidden" name="removetag" value="yes">
                  <input type="hidden" name="pid" value="<?= $puzzid ?>">
                  <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
                  <input type="hidden" name="tagname" value="<?= htmlentities($tagname) ?>">
                  <input type="submit" name="submit" value="Remove">
                </form>
              <?php else: ?>
                <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post" class="inline-form">
                  <input type="hidden" name="addtag" value="yes">
                  <input type="hidden" name="pid" value="<?= $puzzid ?>">
                  <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
                  <input type="hidden" name="tagname" value="<?= htmlentities($tagname) ?>">
                  <input type="submit" name="submit" value="Add">
                </form>
              <?php endif; ?>
            </td>
          </tr>
        <?php endforeach; ?>
      <?php else: ?>
        <tr><td colspan="3"><em>No tags defined in system yet.</em></td></tr>
      <?php endif; ?>
      </tbody>
    </table>

    <br>
    <p><strong>Create &amp; Add New Tag:</strong></p>
    <form action="editpuzzle.php?pid=<?= $puzzid ?>" method="post">
      <input type="hidden" name="newtag" value="yes">
      <input type="hidden" name="pid" value="<?= $puzzid ?>">
      <input type="hidden" name="uid" value="<?= $userid ?>">
            <?= pb_csrf_field() ?>
      <input type="text" name="newtagname" placeholder="new-tag-name" pattern="[a-zA-Z0-9_-]+" title="Alphanumeric, hyphens, and underscores only">
      <input type="submit" name="submit" value="Create &amp; Add Tag">
    </form>
    <small><em>Tag names can only contain letters, numbers, hyphens, and underscores.</em></small>
  </div>
</div>

<!-- Box 4: Hints -->
<div class="info-box">
  <div class="info-box-header" @click="showHints = !showHints">
    <span class="collapse-icon" :class="{ collapsed: !showHints }">▼</span>
    <h3>Hints<?php if (count($puzzleHints) > 0): ?> <span class="badge"><?= count($puzzleHints) ?> pending</span><?php endif; ?></h3>
  </div>
  <div class="info-box-content" v-show="showHints">
    <?php if (count($puzzleHints) > 0): ?>
      <div class="hint-list">
        <?php foreach ($puzzleHints as $hint): ?>
          <div>
            <strong>#<?= $hint->queue_position ?></strong>
            (<?= htmlentities($hint->solver) ?>)
            <?php if ($hint->status === 'ready'): ?>
              <small class="hint-status-ready">[ready]</small>
            <?php elseif ($hint->status === 'submitted'): ?>
              <small class="hint-status-submitted">[submitted]</small>
            <?php endif; ?>
            — <?= htmlentities(mb_strimwidth($hint->request_text, 0, 80, '...')) ?>
          </div>
        <?php endforeach; ?>
      </div>
    <?php else: ?>
      <p><em>No pending hints for this puzzle.</em></p>
    <?php endif; ?>

    <div v-if="!showHintForm">
      <button class="btn-secondary btn-hint-request" @click="showHintForm = true"
              <?= ($puzzleobj->puzzle->status === 'Solved') ? 'disabled title="Puzzle is solved"' : '' ?>>💡 Request Hint</button>
    </div>
    <div v-if="showHintForm">
      <p class="hint-modal-info">
        This will be hint #<?= count($allhints) + 1 ?> in the queue.
        Describe what you've tried and where you're stuck.
      </p>
      <textarea v-model="hintText" class="hint-textarea" rows="4"
                placeholder="We have tried... and are stuck on..."></textarea>
      <div class="modal-actions">
        <button class="btn-secondary" @click="showHintForm = false; hintText = ''">Cancel</button>
        <button @click="submitHint()" :disabled="!hintText.trim()">Add to Queue</button>
      </div>
    </div>
  </div>
</div>

</div>

<script>
const { createApp } = Vue;

createApp({
  data() {
    return {
      showInfo: true,
      showEdit: true,
      showTags: true,
      showHints: true,
      showHintForm: false,
      hintText: ''
    }
  },
  methods: {
    async submitHint() {
      if (!this.hintText.trim()) return;
      try {
        await fetch('./apicall.php?apicall=hints', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-PB-CSRF': (document.cookie.match(/(?:^|;\s*)pb_csrf=([^;]*)/) || [])[1] || ''
          },
          body: JSON.stringify({
            puzzle_id: <?= $puzzid ?>,
            solver: '<?= addslashes($username) ?>',
            request_text: this.hintText.trim()
          })
        });
        location.reload();
      } catch (e) {
        console.error('Failed to submit hint:', e);
        alert('Failed to submit hint request');
      }
    }
  }
}).mount('#app');
</script>

<footer>
  <a href="index.php">← Back to Puzzleboss Home</a>
</footer>
</body>
</html>
