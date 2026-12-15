"""MYSQL.SSL in puzzleboss.yaml -> MySQLdb.connect() keyword arguments.

Production points HOST at a CNAME for the RDS endpoint, which no certificate
names, so the default must encrypt without verifying and must not hand the
client library a CA (it verifies whenever it has one).
"""

import pytest

import pblib


def opts(ssl):
    mysql = {"HOST": "db"}
    if ssl is not None:
        mysql["SSL"] = ssl
    return pblib.mysql_tls_options({"MYSQL": mysql})


def test_no_ssl_block_is_a_plain_connection():
    assert opts(None) == {}
    assert pblib.mysql_tls_options({}) == {}


def test_ssl_block_encrypts_without_verifying_and_withholds_the_ca():
    assert opts({"CA": "/etc/ssl/certs/rds-ca-bundle.pem"}) == {"ssl_mode": "REQUIRED"}


@pytest.mark.parametrize("flag", [True, "true", "True", "yes", 1])
def test_verify_passes_the_ca_and_checks_identity(flag):
    assert opts({"CA": "/ca.pem", "VERIFY": flag}) == {
        "ssl_mode": "VERIFY_IDENTITY",
        "ssl": {"ca": "/ca.pem"},
    }


@pytest.mark.parametrize("flag", [False, "false", "", "no", 0])
def test_falsy_verify_does_not_verify(flag):
    assert opts({"CA": "/ca.pem", "VERIFY": flag}) == {"ssl_mode": "REQUIRED"}


def test_verify_without_a_ca_is_an_error():
    with pytest.raises(ValueError):
        opts({"VERIFY": True})


def test_client_certificate_passes_through_in_both_modes():
    ssl = {"CA": "/ca.pem", "CERT": "/c.pem", "KEY": "/k.pem"}
    assert opts(ssl) == {
        "ssl_mode": "REQUIRED",
        "ssl": {"cert": "/c.pem", "key": "/k.pem"},
    }
    assert opts({**ssl, "VERIFY": True})["ssl"] == {
        "cert": "/c.pem",
        "key": "/k.pem",
        "ca": "/ca.pem",
    }
