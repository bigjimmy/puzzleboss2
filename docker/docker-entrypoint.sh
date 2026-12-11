#!/bin/bash
set -e

echo "=== Puzzleboss Docker Entrypoint ==="

# Wait for MySQL to be fully ready
echo "Waiting for MySQL to be ready..."
until mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss -e "SELECT 1" >/dev/null 2>&1; do
    echo "MySQL is unavailable - sleeping"
    sleep 2
done
echo "MySQL is ready!"

# reset-hunt.py dumps the database with --routines. The schema's functions are
# created by root when the MySQL container initialises, and MySQL only lets a
# non-definer read a routine's body with SHOW_ROUTINE. (In production the
# application user owns the routines, so no grant is needed there.)
mysql -h mysql -u root -prootpassword --skip-ssl -e "GRANT SHOW_ROUTINE ON *.* TO 'puzzleboss'@'%'" \
    || echo "WARNING: could not grant SHOW_ROUTINE; reset-hunt.py's full dump will fail"

# Report whether the TLS material from the ssl-setup service is in place
if grep -q "CA: /var/lib/mysql-certs/ca.pem" /app/puzzleboss.yaml 2>/dev/null; then
    if [ -f /var/lib/mysql-certs/ca.pem ]; then
        echo "SSL certificates found - MySQL SSL connections enabled."
    else
        echo "WARNING: /var/lib/mysql-certs/ca.pem is missing; the app cannot connect."
        echo "  Run: docker-compose down -v && docker-compose up --build"
    fi
else
    echo "SSL not configured in puzzleboss.yaml - using unencrypted connections."
fi

# Create log directories
mkdir -p /var/log/gunicorn /var/log/bigjimmybot

# Check if config table is populated (indicator that DB is initialized)
CONFIG_COUNT=$(mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss -N -e "SELECT COUNT(*) FROM config" 2>/dev/null || echo "0")

if [ "$CONFIG_COUNT" -eq "0" ]; then
    echo "Database appears empty or config table not populated. Re-importing schema..."
    mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss < /app/scripts/puzzleboss.sql
    echo "Schema imported successfully!"
else
    echo "Database already initialized (found $CONFIG_COUNT config entries)"
fi

# Create a test user in the solver table if it doesn't exist
echo "Creating test user if needed..."
mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss <<-EOSQL
    INSERT IGNORE INTO solver (name, fullname)
    VALUES ('testuser', 'Test User');
EOSQL
echo "Test user ready!"

# Set test user as puzztech admin if privs table is empty
PRIVS_COUNT=$(mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss -N -e "SELECT COUNT(*) FROM privs" 2>/dev/null || echo "0")
if [ "$PRIVS_COUNT" -eq "0" ]; then
    echo "Setting up admin privileges for test user..."
    TESTUSER_ID=$(mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss -N -e "SELECT id FROM solver WHERE name='testuser'")
    mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss <<-EOSQL
        INSERT INTO privs (uid, puzztech, puzzleboss)
        VALUES ($TESTUSER_ID, 'YES', 'YES');
EOSQL
    echo "Admin privileges granted to testuser!"
fi

# Update config values for Docker environment (localhost URLs)
echo "Updating config values for Docker environment..."
mysql -h mysql -u puzzleboss -ppuzzleboss123 --skip-ssl puzzleboss <<-EOSQL
    UPDATE config SET val = 'http://localhost/account' WHERE \`key\` = 'ACCT_URI';
    UPDATE config SET val = 'http://localhost' WHERE \`key\` = 'BIN_URI';
    UPDATE config SET val = 'localhost' WHERE \`key\` = 'DOMAINNAME';
    UPDATE config SET val = 'localhost' WHERE \`key\` = 'MAILRELAY';
    UPDATE config SET val = 'noreply@localhost' WHERE \`key\` = 'REGEMAIL';
    UPDATE config SET val = 'Puzzleboss Docker Test Team' WHERE \`key\` = 'TEAMNAME';
    UPDATE config SET val = 'true' WHERE \`key\` = 'REDIS_ENABLED';
    UPDATE config SET val = 'redis' WHERE \`key\` = 'REDIS_HOST';
    UPDATE config SET val = '6379' WHERE \`key\` = 'REDIS_PORT';
    INSERT IGNORE INTO config (\`key\`, val) VALUES
        ('REDIS_ENABLED', 'true'), ('REDIS_HOST', 'redis'), ('REDIS_PORT', '6379');
EOSQL
echo "Config values updated for Docker!"

echo "=== Starting services ==="
exec "$@"
