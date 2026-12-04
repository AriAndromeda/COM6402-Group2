
# US06 – User Access and Audit

## Overview

US06 introduces role-based access control and audit logging
to protect operational changes within HeatShield.

## Authentication and Authorisation

Restricted endpoints require an HTTP Bearer token.

The application stores SHA-256 hashes of access tokens rather
than their original values.

Supported roles:
- staff
- supervisor

Unauthenticated or invalid credentials return HTTP 401.
Authenticated users without the required role receive HTTP 403.

## Protected Operations

| Operation | Endpoint | Roles |
|---|---|---|
| Update support request | PATCH /api/requests/<id> | Staff, Supervisor |
| Delete support request | DELETE /api/requests/<id> | Staff, Supervisor |
| Create cooling centre | POST /api/centres | Staff, Supervisor |
| Create booking | POST /api/bookings | Staff, Supervisor |
| Generate AI triage draft | POST /api/requests/<id>/triage | Staff, Supervisor |
| Edit AI triage draft | PATCH /api/triage-drafts/<id> | Staff, Supervisor |
| Approve AI triage draft | POST /api/triage-drafts/<id>/approve | Staff, Supervisor |
| Reject AI triage draft | POST /api/triage-drafts/<id>/reject | Staff, Supervisor |
| Abandon AI triage draft | POST /api/triage-drafts/<id>/abandon | Staff, Supervisor |

Support-request creation remains publicly accessible to
support assistance submissions.

AI triage drafts are isolated until staff approve them.
Approve/reject/abandon require staff authentication and
write an `AuditLog` row for the deciding staff member.

## Audit Logging

Successful protected changes create database audit records
containing:

- Staff user ID
- Action performed
- Resource type
- Resource ID
- Timestamp

Audit records are committed in the same database transaction
as their corresponding operational changes.

## Staff Provisioning

The internal provision_staff() function generates a secure
token using Python's secrets module and stores its SHA-256
hash in the StaffUser database table.

Accounts can be deactivated using the is_active field.
There is no public staff-registration endpoint.

## Testing

The implementation was verified using pytest, covering:

- Missing and invalid credentials
- Role-based access restrictions
- Authorised operations
- Inactive staff accounts
- Audit record creation
- Rejected booking operations
- Database rollback following simulated audit failure
- Staff provisioning and token generation
- Supervisor permissions
- Unauthenticated / wrong-role AI triage approve and reject
- Audit records for AI triage approve and reject
  (staff identity, action, resource, timestamp)

Run `python -m pytest tests/test_us06.py` for the US06 suite,
including the AI decision auth/audit cases closed after US08c.

## Limitations

- The project does not yet provide a production-ready
  administrative identity-management interface.
- Token rotation and expiry are not implemented.
- The application requires secure HTTPS deployment.
- SQLite audit records are not tamper-proof.
