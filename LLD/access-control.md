# Access checks

## Roles

| Role | Clients visible | Can upload / ask | Can manage firm (clients, members, assignments, metrics) |
|---|---|---|---|
| owner | all clients of the firm | yes | yes |
| admin | all clients of the firm | yes | yes |
| accountant | only clients they are assigned to | in assigned clients | no |
| client | exactly one client workspace (`memberships.client_id`) | in that workspace | no |

## The checks (`practice_desk/auth.py`)

```
caller(request)
  token from the Authorization: Bearer header or the pd_session cookie
  → sessions (by sha256(token)) ⋈ users ⋈ firms ⋈ memberships(firm_id = session.firm_id)
  → Caller{user_id, firm_id, role, bound_client_id}
  401 if missing or expired

require_client(caller, client_id)
  SELECT * FROM clients WHERE id = ? AND firm_id = caller.firm_id
    none          → 404 "Client workspace not found"   (other firm, or does not exist: indistinguishable)
  role owner/admin → allow
  role client      → allow only if bound_client_id == client_id, else 403
  role accountant  → allow only if (client_id, user_id) is in assignments, else 403

require_document(caller, document_id)
  SELECT * FROM documents WHERE id = ? AND firm_id = caller.firm_id → 404 if none
  then require_client(caller, document.client_id)
```

## Where each check runs

| Data | Route(s) | Check |
|---|---|---|
| Files | `/documents/{id}/file`, `/documents/{id}/pages/{n}/image` | `require_document` |
| Status | `/clients/{id}/documents`, `/documents/{id}` | `require_client` / `require_document` |
| Extracted data | `/documents/{id}/extraction`, `/clients/{id}/export` | `require_document` / `require_client` |
| Chat history | `/clients/{id}/chat`, `/clients/{id}/chat/{session}` | `require_client`, and the session must match (user, client, firm) |
| Search | `/clients/{id}/search`, and the chat retrieval | `require_client`; SQL filters `c.firm_id = ? AND c.client_id = ? AND d.status = 'ready'` |
| Citation links | UI route → the routes above | same checks |
| Document filter in chat | `document_id` in the chat body | `require_document`, and the document must be in the URL's client |
| Retry and delete | `/documents/{id}/retry`, `DELETE /documents/{id}` | `require_document` |
| Firm management | `/firm/members`, `/clients` (POST), `/clients/{id}/assignments` | `require_admin`, plus `require_client` for the target |

## Rules worth stating

* **Firm id comes from the session only.** It is never taken from a path or a body, so changing an id in a URL cannot switch tenants.
* **Signup creates a new firm.** Signing up with the name of an existing firm makes a different firm. Re-registering an existing email is refused (409). Joining a firm takes an owner or admin.
* **Cache keys start with firm and client.** The lookup also filters on both columns, so one workspace's cached answer cannot be served to another.
* **Chat context is per client.** The previous question used for follow-ups is read only from a session bound to the same user and client. Sending another client's `session_id` starts a fresh session (tested).
* **Every access rule is tested.** See `tests/test_access.py`: each data route answers 403 for an unassigned member of the same firm and 404 for a member of another firm. Eval checks A1 and A2 confirm this over HTTP.
