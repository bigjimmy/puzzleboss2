#!/usr/bin/env python3

import sys
import os
import yaml
import subprocess
import re
import csv
import datetime
import requests
from pathlib import Path

# Get the project root directory (parent of scripts directory)
PROJECT_ROOT = Path(__file__).parent.parent.resolve()
SCRIPTS_DIR = Path(__file__).parent.resolve()


def debug_log(message):
    """Simple logging function"""
    timestamp = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
    print(f"[{timestamp}] {message}", flush=True)


def get_config():
    """Load configuration from yaml file"""
    try:
        with open(PROJECT_ROOT / "puzzleboss.yaml") as f:
            return yaml.load(f, Loader=yaml.FullLoader)
    except Exception as e:
        print(f"Error loading puzzleboss.yaml: {e}")
        sys.exit(1)


def check_backup_permissions(backups_dir: Path) -> bool:
    """Check if we have write permissions for the backup directory"""
    try:
        # Check if directory exists and is writable
        if backups_dir.exists():
            if not os.access(backups_dir, os.W_OK):
                print(
                    f"Error: Backup directory {backups_dir} exists but is not writable"
                )
                print("Try running the script with sudo: sudo ./reset-hunt.py")
                return False
        else:
            # Try to create the directory
            backups_dir.mkdir(parents=True, exist_ok=True)
            if not os.access(backups_dir, os.W_OK):
                print(
                    f"Error: Cannot write to newly created backup directory {backups_dir}"
                )
                print("Try running the script with sudo: sudo ./reset-hunt.py")
                return False

        # Test write permission by creating a temporary file
        test_file = backups_dir / ".permission_test"
        try:
            test_file.touch()
            test_file.unlink()
        except Exception as e:
            print(f"Error: Cannot write to backup directory {backups_dir}: {e}")
            print("Try running the script with sudo: sudo ./reset-hunt.py")
            return False

        return True
    except Exception as e:
        print(f"Error checking backup directory permissions: {e}")
        print("Try running the script with sudo: sudo ./reset-hunt.py")
        return False


def is_mysql_client():
    """Detect if mysqldump is MySQL (not MariaDB) client"""
    try:
        result = subprocess.run(
            ["mysqldump", "--version"], capture_output=True, text=True, check=True
        )
        # MySQL client will have "MySQL" in version, MariaDB will have "MariaDB"
        return "MariaDB" not in result.stdout
    except Exception:
        # If we can't detect, assume MySQL for backward compatibility
        return True


def mysql_cli_tls_args(config, mysql_client=None):
    """TLS flags for the mysql / mysqldump command line, from MYSQL.SSL in puzzleboss.yaml.

    Same meaning as pblib.mysql_tls_options: no SSL block is a plain
    connection, an SSL block requires TLS without checking the certificate,
    and SSL.VERIFY also checks it against SSL.CA. The two client families
    spell this differently, and MariaDB's verifies the certificate by default,
    so without these flags it refuses a server whose CA it was never given.
    """
    if mysql_client is None:
        mysql_client = is_mysql_client()
    ssl = config.get("MYSQL", {}).get("SSL")
    if not ssl:
        # MySQL's default (use TLS if offered, unverified) already works.
        return [] if mysql_client else ["--skip-ssl"]

    verify = str(ssl.get("VERIFY", "")).strip().lower() in ("true", "1", "yes")
    if verify and "CA" not in ssl:
        raise ValueError("MYSQL.SSL.VERIFY is set but MYSQL.SSL.CA is missing")
    if mysql_client:
        if verify:
            return ["--ssl-mode=VERIFY_IDENTITY", f"--ssl-ca={ssl['CA']}"]
        return ["--ssl-mode=REQUIRED"]
    if verify:
        return ["--ssl", f"--ssl-ca={ssl['CA']}", "--ssl-verify-server-cert"]
    return ["--ssl", "--skip-ssl-verify-server-cert"]


def _redact(cmd):
    """Mask the -pPASSWORD argument mysql/mysqldump require on the command line."""
    return [re.sub(r"^-p.+", "-p<redacted>", a) for a in cmd]


def run_command(cmd, error_msg):
    """Run a shell command and handle errors"""
    debug_log(f"Running command: {' '.join(_redact(cmd))}")
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"Error: {error_msg}")
        print(f"Command output: {e.stderr}")
        return False


def dump_table(config, table_name, output_file):
    """Dump a table using mysqldump"""
    debug_log(f"Dumping {table_name} table to {output_file}")

    cmd = [
        "mysqldump",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        "--no-tablespaces",
    ]

    # Only add --set-gtid-purged for MySQL client (not MariaDB)
    if is_mysql_client():
        cmd.append("--set-gtid-purged=OFF")

    cmd.extend(
        [
            "--add-drop-table",
            config["MYSQL"]["DATABASE"],
            table_name,
            "-r",
            str(output_file),
        ]
    )

    return run_command(cmd, f"Failed to dump table {table_name}")


def _unescape_mysql(field):
    """Undo the escaping the mysql client applies in batch mode.

    Batch output is tab-separated with \\0 \\n \\r \\t and backslash itself
    escaped, so a value containing a tab or a newline never breaks the row.

    NULL is not escaped: the client prints it as the text NULL, exactly as it
    shows on screen, and a stored string "NULL" is indistinguishable from it.
    That is left alone. These exports are for reading, and the columns that
    are actually nullable here never hold that string.
    """
    if "\\" not in field:
        return field
    out = []
    i = 0
    escapes = {"0": "\0", "n": "\n", "r": "\r", "t": "\t", "\\": "\\"}
    while i < len(field):
        if field[i] == "\\" and i + 1 < len(field):
            out.append(escapes.get(field[i + 1], field[i + 1]))
            i += 2
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def dump_query_csv(config, query, output_file, label):
    """Write one query's results to a CSV file.

    Goes through the mysql client rather than a driver because the utility
    server has no Python MySQL module, and through the client rather than
    SELECT ... INTO OUTFILE because that writes on the database host, which
    is RDS.
    """
    debug_log(f"Writing {label} CSV to {output_file}")
    cmd = [
        "mysql",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        "--batch",  # tab-separated with escaping; do NOT add --raw
        config["MYSQL"]["DATABASE"],
        "-e",
        query,
    ]
    debug_log(f"Running command: {' '.join(_redact(cmd))}")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as e:
        print(f"Error: failed to export {label} to CSV")
        print(f"Command output: {e.stderr}")
        return False

    lines = result.stdout.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        # The client prints no header for an empty result, so a hunt with no
        # puzzles or no activity lands here. The query itself succeeded
        # (check=True above); write an empty file rather than refusing to
        # reset a hunt that is already empty.
        debug_log(f"{label}: 0 rows (empty file written)")

    with open(output_file, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        for line in lines:
            writer.writerow([_unescape_mysql(f) for f in line.split("\t")])
    if lines:
        debug_log(f"{label}: {len(lines) - 1} rows")
    return True


def dump_full_database(config, output_file):
    """Dump the entire database using mysqldump"""
    debug_log(f"Dumping full database to {output_file}")

    cmd = [
        "mysqldump",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        "--no-tablespaces",
    ]

    # Only add --set-gtid-purged for MySQL client (not MariaDB)
    if is_mysql_client():
        cmd.append("--set-gtid-purged=OFF")

    cmd.extend(
        [
            # Stored functions are NOT dumped by default, and all three views call
            # them -- without this the backup restores to a broken database.
            "--routines",
            # Consistent snapshot without locking (everything is InnoDB).
            "--single-transaction",
            "--add-drop-database",
            "--databases",
            config["MYSQL"]["DATABASE"],
            "-r",
            str(output_file),
        ]
    )

    return run_command(cmd, "Failed to dump full database")


def drop_all_views(config):
    """Drop all views in the database to avoid DEFINER issues"""
    debug_log("Dropping all views to avoid DEFINER privilege issues")

    cmd = [
        "mysql",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        config["MYSQL"]["DATABASE"],
        "-N",  # No column names
        "-B",  # Batch mode
        "-e",
        "SELECT TABLE_NAME FROM information_schema.VIEWS WHERE TABLE_SCHEMA = DATABASE();",
    ]

    try:
        # Get list of views
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        views = result.stdout.strip().split("\n")
        views = [v.strip() for v in views if v.strip()]

        if not views:
            debug_log("No views to drop")
            return True

        debug_log(f"Found {len(views)} views to drop")

        # Drop each view
        for view in views:
            drop_cmd = [
                "mysql",
                "-h",
                config["MYSQL"]["HOST"],
                "-u",
                config["MYSQL"]["USERNAME"],
                f"-p{config['MYSQL']['PASSWORD']}",
                *mysql_cli_tls_args(config),
                config["MYSQL"]["DATABASE"],
                "-e",
                f"DROP VIEW IF EXISTS `{view}`;",
            ]
            subprocess.run(drop_cmd, capture_output=True, text=True, check=True)
            debug_log(f"Dropped view: {view}")

        return True
    except Exception as e:
        debug_log(f"Warning: Could not drop views: {e}")
        # Don't fail if we can't drop views - the schema load might still work
        return True


def load_sql_file(config, sql_file):
    """Load an SQL file using mysql command"""
    debug_log(f"Loading SQL file: {sql_file}")

    cmd = [
        "mysql",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        config["MYSQL"]["DATABASE"],
    ]

    try:
        # Read the SQL file and strip DEFINER clauses for RDS compatibility
        with open(sql_file, "r") as f:
            sql_content = f.read()

        # Remove DEFINER clauses (common in views/stored procedures)
        # This is necessary for AWS RDS which doesn't grant SYSTEM_USER privilege
        import re

        sql_content = re.sub(
            r"DEFINER\s*=\s*`[^`]+`@`[^`]+`\s*", "", sql_content, flags=re.IGNORECASE
        )

        # Execute the modified SQL
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = process.communicate(input=sql_content)

        if process.returncode != 0:
            print(f"Error loading SQL file {sql_file}")
            print(f"Error output: {stderr}")
            return False
        return True
    except Exception as e:
        print(f"Error loading SQL file {sql_file}: {e}")
        return False


def imds(path):
    """Read one EC2 instance-metadata path (IMDSv2). Raises off EC2."""
    import urllib.request

    req = urllib.request.Request(
        "http://169.254.169.254/latest/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
    )
    token = urllib.request.urlopen(req, timeout=2).read().decode()
    req = urllib.request.Request(
        "http://169.254.169.254/latest/" + path,
        headers={"X-aws-ec2-metadata-token": token},
    )
    return urllib.request.urlopen(req, timeout=2).read().decode()


S3_BACKUP_BUCKET = "puzzleboss-hunt-backups"


def upload_backups_to_s3(backup_dir, label):
    """Gzip every dump and CSV export in backup_dir and upload to the bucket.

    The local copies live on the utility's root volume, which a rebuild
    discards, so S3 is the durable copy. This host can write to that bucket
    but not read or delete (IAM grants PutObject only, and the bucket policy
    denies this role Get/Delete/List a second time), so a compromise here
    cannot exfiltrate or destroy previous hunts' backups.

    Returns the s3:// prefix, or None if not running on EC2. Raises on a real
    failure so the caller can abort before wiping anything.
    """
    import gzip
    import json
    import shutil

    try:
        region = json.loads(imds("dynamic/instance-identity/document"))["region"]
    except Exception:
        debug_log(
            "Not running on EC2 (no instance metadata); skipping S3 backup upload"
        )
        return None

    prefix = f"s3://{S3_BACKUP_BUCKET}/db/{label}"
    sources = sorted(
        list(Path(backup_dir).glob("*.sql")) + list(Path(backup_dir).glob("*.csv"))
    )
    for sql_file in sources:
        gz_path = sql_file.with_suffix(sql_file.suffix + ".gz")
        with open(sql_file, "rb") as src, gzip.open(gz_path, "wb") as dst:
            shutil.copyfileobj(src, dst)
        debug_log(
            f"Uploading {gz_path.name} ({gz_path.stat().st_size} bytes) to {prefix}/"
        )
        subprocess.run(
            [
                "aws",
                "--region",
                region,
                "s3",
                "cp",
                str(gz_path),
                f"{prefix}/{gz_path.name}",
                "--sse",
                "AES256",
                "--only-show-errors",
            ],
            check=True,
        )
        gz_path.unlink()
    debug_log(f"Backups uploaded to {prefix}/")
    return prefix


def snapshot_tsdb_volume(label: str):
    """Snapshot the utility server's Prometheus data volume (hunt telemetry).

    Prometheus keeps 25 months (760d / 40 GB), so this is a durable archive of a hunt rather than a race against retention.
    An EBS snapshot of the data volume is a cheap, durable copy that can be
    turned back into a volume and mounted later. Returns the snapshot id,
    None if not running on EC2 (dev/docker), or raises on a real failure.

    The volume is found by tag on the instance we're running on, so this
    needs no hardcoded ids. The filesystem is frozen for the ~1s it takes to
    initiate the snapshot (point-in-time consistency); Prometheus tolerates
    crash-consistent snapshots anyway, so the freeze is best-effort.
    """
    import json

    try:
        instance_id = imds("meta-data/instance-id")
        region = json.loads(imds("dynamic/instance-identity/document"))["region"]
    except Exception:
        debug_log("Not running on EC2 (no instance metadata); skipping TSDB snapshot")
        return None

    aws = ["aws", "--region", region, "--output", "json"]
    out = subprocess.run(
        aws
        + [
            "ec2",
            "describe-volumes",
            "--filters",
            f"Name=attachment.instance-id,Values={instance_id}",
            "Name=tag:Name,Values=puzzleboss-prometheus-data",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    vols = json.loads(out)["Volumes"]
    if not vols:
        raise RuntimeError(
            "no volume tagged puzzleboss-prometheus-data is attached to this instance"
        )
    vol_id = vols[0]["VolumeId"]
    mount = "/var/lib/prometheus"

    frozen = False
    if os.geteuid() == 0:
        subprocess.run(["sync"], check=False)
        frozen = (
            subprocess.run(["fsfreeze", "-f", mount], capture_output=True).returncode
            == 0
        )
        if not frozen:
            debug_log(
                f"fsfreeze of {mount} failed; taking a crash-consistent snapshot instead"
            )
    else:
        debug_log("not root; taking a crash-consistent snapshot (no fsfreeze)")
    try:
        out = subprocess.run(
            aws
            + [
                "ec2",
                "create-snapshot",
                "--volume-id",
                vol_id,
                "--description",
                f"puzzleboss Prometheus TSDB archive ({label})",
                "--tag-specifications",
                "ResourceType=snapshot,Tags=["
                f"{{Key=Name,Value=puzzleboss-prometheus-{label}}},"
                "{Key=Project,Value=puzzleboss},"
                "{Key=Purpose,Value=hunt-telemetry-archive}]",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    finally:
        if frozen:
            subprocess.run(["fsfreeze", "-u", mount], check=False)
    snap_id = json.loads(out)["SnapshotId"]
    debug_log(
        f"TSDB snapshot started: {snap_id} of {vol_id} (completes in the background)"
    )
    return snap_id


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Reset hunt database (DESTRUCTIVE)")
    parser.add_argument(
        "--yes-i-am-sure-i-want-to-destroy-all-data",
        action="store_true",
        help="Bypass interactive confirmation (DANGEROUS - for automated testing only)",
    )
    parser.add_argument(
        "--tsdb-snapshot-only",
        action="store_true",
        help="Only snapshot the Prometheus data volume (non-destructive). Run this right after a hunt.",
    )
    parser.add_argument(
        "--skip-tsdb-snapshot",
        action="store_true",
        help="Reset without snapshotting the Prometheus data volume",
    )
    parser.add_argument(
        "--skip-s3-backup",
        action="store_true",
        help="Reset without copying the database backups to S3 (they then exist "
        "only on this server, and a rebuild discards them)",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("PUZZLEBOSS_API_URL"),
        help="Base URL of the Flask API for the post-reset cache flush "
        "(default: $PUZZLEBOSS_API_URL, else API.APIURI from puzzleboss.yaml)",
    )
    args = parser.parse_args()

    if args.tsdb_snapshot_only:
        label = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        snap = snapshot_tsdb_volume(label)
        print(f"TSDB snapshot: {snap}" if snap else "No snapshot taken (not on EC2)")
        sys.exit(0 if snap else 1)

    print("==WARNING!!!===WARNING!!!===WARNING!!!===WARNING==")
    print("")
    print("Hunt reset: This will ERASE ALL PROGRESS AND PUZZLE DATA")
    print("Solver database, tags, and configuration will be preserved")
    print()
    print("DO NOT DO THIS DURING HUNT!")
    print()

    if args.yes_i_am_sure_i_want_to_destroy_all_data:
        print("WARNING: Using --yes-i-am-sure-i-want-to-destroy-all-data flag")
        print("Proceeding with automated reset...")
    else:
        confirmation = input("Enter the phrase IWANTTODESTROYTHEHUNT to continue: ")
        if confirmation != "IWANTTODESTROYTHEHUNT":
            print("ABORTED.")
            sys.exit(2)

    print("OK. You asked for it.")

    # Load configuration
    config = get_config()

    # Create backup directory with timestamp under scripts/backups
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups_dir = SCRIPTS_DIR / "backups"
    backup_dir = backups_dir / timestamp

    # Check backup directory permissions before proceeding
    if not check_backup_permissions(backups_dir):
        print("Error: Cannot proceed without write access to backup directory")
        sys.exit(1)

    # Create timestamped backup directory
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"Error creating backup directory {backup_dir}: {e}")
        sys.exit(1)

    # Create full database backup
    full_backup_file = backup_dir / "full_database_backup.sql"
    if not dump_full_database(config, full_backup_file):
        print("Failed to create full database backup. Aborting.")
        sys.exit(1)

    # Tables to preserve
    preserve_tables = ["solver", "privs", "config", "tag"]

    # Backup tables we want to preserve
    for table in preserve_tables:
        if not dump_table(config, table, backup_dir / f"{table}.sql"):
            print(f"Failed to backup {table} table. Aborting.")
            sys.exit(1)

    # Human-readable archive of the hunt that just happened. The SQL dumps can
    # restore the database; these are for reading afterwards (scoring, stats,
    # "what happened at 3am") without standing a database back up. Activity
    # carries resolved puzzle and solver names because the ids stop meaning
    # anything once the tables behind them are wiped.
    csv_exports = [
        ("puzzle_view.csv", "SELECT * FROM puzzle_view", "puzzle view"),
        (
            "activity.csv",
            """SELECT a.*, p.name AS puzzle_name, s.name AS solver_name
               FROM activity a
               LEFT JOIN puzzle p ON p.id = a.puzzle_id
               LEFT JOIN solver s ON s.id = a.solver_id
               ORDER BY a.id""",
            "activity log",
        ),
    ]
    for filename, query, label in csv_exports:
        if not dump_query_csv(config, query, backup_dir / filename, label):
            print(f"Failed to export {label}. Aborting.")
            sys.exit(1)

    # Copy the dumps off this server before anything destructive. The local
    # ones are on the root volume, which a rebuild discards.
    s3_prefix = None
    if args.skip_s3_backup:
        debug_log("Skipping S3 backup upload (--skip-s3-backup)")
    else:
        try:
            s3_prefix = upload_backups_to_s3(backup_dir, timestamp)
        except Exception as e:
            print(f"Failed to upload backups to S3: {e}")
            print(
                "Aborting. Re-run with --skip-s3-backup to reset without an off-server copy."
            )
            sys.exit(1)

    # Archive the Prometheus data volume before touching anything. Abort on a
    # real failure, same as a failed DB backup; skip quietly when not on EC2.
    tsdb_snapshot = None
    if args.skip_tsdb_snapshot:
        debug_log("Skipping TSDB snapshot (--skip-tsdb-snapshot)")
    else:
        try:
            tsdb_snapshot = snapshot_tsdb_volume(timestamp)
        except Exception as e:
            print(f"Failed to snapshot the Prometheus data volume: {e}")
            print("Aborting. Re-run with --skip-tsdb-snapshot to reset without it.")
            sys.exit(1)

    # Drop and recreate the entire database to avoid DEFINER privilege issues
    debug_log(f"Dropping and recreating database {config['MYSQL']['DATABASE']}")

    drop_create_cmd = [
        "mysql",
        "-h",
        config["MYSQL"]["HOST"],
        "-u",
        config["MYSQL"]["USERNAME"],
        f"-p{config['MYSQL']['PASSWORD']}",
        *mysql_cli_tls_args(config),
        "-e",
        f"DROP DATABASE IF EXISTS {config['MYSQL']['DATABASE']}; CREATE DATABASE {config['MYSQL']['DATABASE']};",
    ]

    try:
        subprocess.run(drop_create_cmd, capture_output=True, text=True, check=True)
        debug_log("Database dropped and recreated successfully")
    except subprocess.CalledProcessError as e:
        print(f"Error dropping and recreating database: {e.stderr}")
        print("Failed to reset database. Aborting.")
        sys.exit(1)

    # Load schema into fresh database
    schema_file = SCRIPTS_DIR / "puzzleboss.sql"
    if not schema_file.exists():
        print("Cannot find puzzleboss.sql schema file. Aborting.")
        sys.exit(1)

    # Load all tables using schema (DEFINER clauses will be stripped automatically)
    if not load_sql_file(config, schema_file):
        print("Failed to load schema. Aborting.")
        sys.exit(1)

    # Restore preserved tables
    for table in preserve_tables:
        if not load_sql_file(config, backup_dir / f"{table}.sql"):
            print(f"Failed to restore {table} table. Aborting.")
            sys.exit(1)

    # Flush Redis: the /all blob self-heals in 15s, but the lastact hash is
    # never invalidated by the app and puzzle ids restart after a reset, so
    # without this the new hunt's puzzles would show last hunt's activity.
    api_base = args.api_url or config.get("API", {}).get(
        "APIURI", "http://localhost:5000"
    )
    debug_log(f"Flushing cache via {api_base}/cache/flush ...")
    cache_flushed = False
    try:
        resp = requests.post(f"{api_base}/cache/flush", timeout=10)
        if resp.ok:
            debug_log("Cache flushed")
            cache_flushed = True
        else:
            debug_log(
                f"Warning: cache flush returned status {resp.status_code}: {resp.text[:200]}"
            )
    except Exception as e:
        debug_log(f"Warning: could not reach the API to flush the cache: {e}")
    if not cache_flushed:
        print()
        print("WARNING: the Redis cache was NOT flushed. Until it is, /all will show")
        print("stale last-activity data for the new hunt's puzzles. Run manually:")
        print(f"    curl -X POST {api_base}/cache/flush")
        print("(or re-run with --api-url pointing at a reachable API)")

    print("\nHunt reset completed successfully!")
    print(f"Backups saved in: {backup_dir}")
    if tsdb_snapshot:
        print(
            f"Prometheus TSDB snapshot: {tsdb_snapshot} (EBS, tagged Purpose=hunt-telemetry-archive)"
        )
    print(f"Full database backup: {full_backup_file}")
    print(f"Readable archive: {backup_dir}/puzzle_view.csv, {backup_dir}/activity.csv")
    if s3_prefix:
        print(
            f"Off-server copy: {s3_prefix}/ (SSE-S3 encrypted; restoring is an admin action)"
        )
    else:
        print(
            "NOTE: no off-server copy was made -- these backups live only on this server."
        )


if __name__ == "__main__":
    main()
