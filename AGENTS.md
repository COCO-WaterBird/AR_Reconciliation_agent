# Agent Rules

## Test Data Isolation

All automated tests, UAT, integration tests, and demo validation must use isolated temporary workspaces and test databases.

Never write to, overwrite, reset, or delete active user data, reconciliation results, approval history, or ledger records.

Any destructive data recovery requires explicit user approval.

Verify workspace isolation before running tests that modify financial state.
