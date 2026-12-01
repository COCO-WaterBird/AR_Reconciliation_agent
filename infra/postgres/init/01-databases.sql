-- Runs once, when the Postgres volume is first created.
-- ar_dev is created by POSTGRES_DB.  ar_test is the only database the
-- automated tests may use (tests/infra.py refuses any other name).
CREATE DATABASE ar_test;
