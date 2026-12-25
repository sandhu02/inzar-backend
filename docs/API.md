# Inzar Backend API Reference

Base URL: `/api/v1`

Successful responses return the payload itself (an object or a list), as the
OpenAPI schema describes. Every failed request uses one error envelope:
```json
{
  "status": false,
  "success": false,
  "status_code": 404,
  "message": "Human readable error description",
  "error": {
    "code": "machine_readable_code",
    "message": "Human readable error description",
    "details": {}
  },
  "data": null
}
```

---

## 1. Authentication & Users

### `POST /api/v1/auth/signup`
Creates a new account with email and strong password, then emails a 6-digit verification code.
- **Body**: `{ "email": "...", "password": "...", "display_name": "..." }`
- **Response (201)**: User object with tokens.
- **Delivery failure (503)**: `email_delivery_failed`; the signup transaction is rolled back.

### `POST /api/v1/auth/verify-email`
Redeems the 6-digit verification code and signs the user in.
- **Body**: `{ "email": "...", "code": "123456" }`
- **Response (200)**: Same shape as login: `{ "access_token": "...", "refresh_token": "...", "user": {...} }`.
- **Invalid code (400)**: `invalid_code` for a wrong, expired, used or locked code. Codes expire after 15 minutes and lock after 5 wrong attempts; only the most recently sent code is valid.
- **Malformed code (422)**: `validation_error` when the code isn't exactly 6 digits.

### `POST /api/v1/auth/login`
Authenticates with email and password. Email verification is required before a session is issued; unverified accounts receive `403 email_not_verified`. Invalid credentials use the same response whether the account exists or the password is incorrect.
- **Body**: `{ "email": "...", "password": "..." }`
- **Response (200)**: `{ "access_token": "...", "refresh_token": "...", "user": {...} }`

### `POST /api/v1/auth/resend-verification`
Emails a new verification code for an unverified account and invalidates the previous one.
- **Body**: `{ "email": "..." }`
- **Response (200)**: Generic confirmation that does not disclose whether the account exists or is verified.
- **Limits**: one code per 60 seconds and 5 per hour per account. Requests inside those limits still return 200 but send nothing, and the previous code stays valid, so clients should show a 60-second resend countdown.
- **Delivery failure (503)**: `email_delivery_unavailable` or `email_delivery_failed`.

### `POST /api/v1/auth/forgot-password`
Emails a 6-digit password reset code (same expiry, attempt and resend limits as verification codes).
- **Body**: `{ "email": "..." }`
- **Response (200)**: Generic confirmation.

### `POST /api/v1/auth/reset-password`
Sets a new password with the reset code and revokes every existing session.
- **Body**: `{ "email": "...", "code": "123456", "new_password": "..." }`
- **Response (200)**: Confirmation message. Errors: `weak_password` (checked before the code, so it doesn't use an attempt) or `invalid_code`.

### `POST /api/v1/auth/google`
Authenticates with Google ID token.
- **Body**: `{ "id_token": "..." }`
- **Response (200)**: Auth tokens and profile.

### `POST /api/v1/auth/refresh`
Rotates refresh token. If token reuse is detected, all tokens in the family are revoked immediately.
- **Body**: `{ "refresh_token": "..." }`
- **Response (200)**: Rotated access and refresh tokens.

### `POST /api/v1/auth/logout`
Revokes the current refresh token.
- **Body**: `{ "refresh_token": "..." }`
- **Response (204)**: No Content.

### `GET /api/v1/me`
Retrieves the signed-in user's profile: `id`, `email`, `display_name`, `role`,
`email_verified`, `has_password` (false for Google-only accounts), `google_linked`,
`created_at` and `report_count`.

### `PATCH /api/v1/me`
Updates the display name. Send `{"display_name": "..."}`; an empty or blank name
clears it, and leaving the field out keeps the current one. Unknown fields are refused.

### `DELETE /api/v1/me`
Deletes the account: access and refresh tokens stop working at once, alert settings,
devices and pending codes are removed, and the email and Google identity are freed so
the person can sign up again later. Reports stay, without any link to the person.

### `GET /api/v1/me/export`
Everything stored about the user: profile, reports (approximate public locations
only), alert settings, registered devices (platform and last seen), and how many
flags they have submitted.

---

## 2. Categories & Configuration

### `GET /api/v1/categories` (Public)
Lists all active incident categories ordered by sort order and name. Cached with short TTL.
- **Response (200)**: List of categories with slug, name, icon key, color, and urgency.

### `GET /api/v1/config` (Public)
Returns client configuration constants (max search radius, allowed radius presets, fuzz distance).

---

## 3. Incidents & Reporting

### `POST /api/v1/incidents` (Auth)
Submits a new incident report and returns signed Cloudinary direct upload parameters.
- **Body**:
  ```json
  {
    "category_id": "uuid",
    "title": "Road hazard near 5th ave",
    "description": "Fallen tree blocking the north lane",
    "latitude": 40.7128,
    "longitude": -74.0060,
    "place_label": "Downtown"
  }
  ```
- **Response (201)**:
  ```json
  {
    "incident_id": "uuid",
    "review_status": "awaiting_media",
    "upload_params": {
      "upload_url": "https://api.cloudinary.com/...",
      "api_key": "...",
      "timestamp": 1730000000,
      "folder": "inzar/incidents/uuid",
      "signature": "..."
    }
  }
  ```

### `POST /api/v1/incidents/{id}/media/upload-params` (Auth, reporter)
Fresh signed upload parameters for a report still in `awaiting_media`, e.g. when the
first ones expired before the photo could be sent. Same shape as the submit response.
`409 photo_not_expected` once the photo has arrived.

### `POST /api/v1/incidents/{id}/media/confirm` (Auth, reporter)
Confirms image upload with Cloudinary and advances status to `checking`, queuing background review.
- The public id must be inside this report's upload folder
  (`{CLOUDINARY_UPLOAD_FOLDER}/{incident_id}/...`), otherwise `400 media_not_for_incident`.
- Confirming again after the photo arrived returns the current state (no duplicate review).
- If every review attempt fails, the report goes to `needs_review` for a moderator.
- **Body**:
  ```json
  {
    "cloudinary_public_id": "inzar/incidents/...",
    "secure_url": "https://res.cloudinary.com/...",
    "width": 1920,
    "height": 1080
  }
  ```

### `GET /api/v1/incidents/{id}/status` (Auth, reporter or moderator)
Returns `review_status`, `review_reason`, `verification_label`, `lifecycle_status` and
`published_at`. `401` without a token, `403` for other users.

Review outcomes: `published`, `needs_review` (a moderator decides), `rejected` (with a
reporter-facing `review_reason`). `verification_label` is `ai_reviewed` only when the AI
review actually looked at the photo, and `community_corroborated` once enough people
confirmed the report.

### `POST /api/v1/incidents/{id}/resubmit` (Auth, reporter)
For a `rejected` report: optionally change `category_id`, `title` or `description`, and get
new upload parameters. The report goes back to `awaiting_media`.

### `DELETE /api/v1/incidents/{id}` (Auth, reporter)
Discards one of your reports that never went live: its photo never arrived
(`awaiting_media`) or it was not approved (`rejected`). The report and its photo are
deleted. **Response (204)**. `409 incident_not_deletable` in any other state (live reports
stay, others rely on them), `403` for other users.

### `GET /api/v1/me/incidents` (Auth)
Retrieves incidents submitted by the current authenticated user, filterable by `review_status`.
Each item has `category_slug`, `review_reason`, `reported_at`, `resolved_at`, `age_minutes`
and `media_url`.

---

## 4. Map & Details

### `GET /api/v1/incidents` (Public)
Spatial query for active published incidents using PostGIS `ST_DWithin` or bounding box.
- **Query Params**:
  - `lat`, `lon`, `radius_km` (Radius search) OR
  - `min_lat`, `min_lon`, `max_lat`, `max_lon` (Bounding box)
  - `category_id`: optional UUID
  - `clustered`: boolean (grid clustering for low zoom)
- **Response (200)**: List of map items: `id`, `category_id`, `category_slug`, `title`,
  `description`, approximate `latitude`/`longitude`, `place_label`, `urgency`,
  `age_minutes`, `reported_at`, `distance_m` (when a centre was given),
  `verification_label`, `lifecycle_status` (`active` or `stale`), `last_confirmed_at`
  and `media_thumbnail_url`. With `clustered=true`, grid clusters (`latitude`,
  `longitude`, `count`); the category filter applies to clusters too.

### `GET /api/v1/incidents/{id}` (Public, optional auth)
Detailed public incident information. Never exposes reporter ID, email, or exact coordinates.
- Pass `lat`/`lon` to get `distance_m`.
- Adds `confirm_count`, `is_mine` and `my_flags` (the flag types the signed-in viewer
  already sent).
- Everyone else gets `404` for unpublished reports and `410 Gone` for expired ones. The
  reporter (with their token) and moderators can open the report in any state and also
  get `review_reason`.

### `POST /api/v1/incidents/{id}/flags` (Auth)
Flag a live (`active` or `stale`) published report as `confirm` ("I see it too"),
`incorrect`, `abuse`, or `resolved`. One flag of each type per person; `409` for a
repeat, `400 cannot_flag_own_report` for the reporter, `400 incident_not_active` for
reports that are not live.
- `confirm` keeps the report active, extends its expiry and, at
  `corroboration_threshold` confirmations (global setting, default 2), sets
  `community_corroborated`. Other flag types never corroborate.
- Abuse or incorrect flags reaching `abuse_flag_hide_threshold` send the report back to `needs_review`.
- Resolved flags reaching the category's `resolve_flag_threshold` resolve the report and
  notify the people who were alerted about it.
- **Response (201)**: the flag plus the report's `verification_label`, `lifecycle_status`
  and `confirm_count`.

### `POST /api/v1/incidents/{id}/resolve` (Auth)
Reporter or moderator marks a live report resolved (repeating it is harmless). People who
were alerted about it get a "resolved" notification.

### Lifecycle
The worker sweeps every `LIFECYCLE_SWEEP_INTERVAL_SECONDS`: published reports past
`expires_at` become `expired`; active reports nobody confirmed for the category's
`stale_after_minutes` become `stale`; stale reports confirmed again become `active`.

---

## 5. Alerts & Push

### `GET /api/v1/me/alert-preferences` (Auth)
Gets user alert center, radius, categories, and urgency settings.

### `PUT /api/v1/me/alert-preferences` (Auth)
Updates alert preferences.

### `POST /api/v1/me/devices` (Auth)
Registers push device token (`android`, `ios`, `web`).

### `DELETE /api/v1/me/devices/{token}` (Auth)
Unregisters push device token.

---

## 6. Admin & Moderation

- `GET /api/v1/admin/incidents`: Filter, search, and list all incidents across all review and lifecycle statuses.
- `GET /api/v1/admin/moderation/queue`: Moderation review queue.
- `POST /api/v1/admin/moderation/{id}/approve`: Approve report -> published.
- `POST /api/v1/admin/moderation/{id}/reject`: Reject report with mandatory reason.
- `GET /api/v1/admin/flags`: Review reported community flags.
- `PATCH /api/v1/admin/flags/{id}`: Dismiss flag.
- `GET /api/v1/admin/users`: Search users and view report counts.
- `PATCH /api/v1/admin/users/{id}`: Suspend/unsuspend account or update role (`admin`, `moderator`).
- `GET /api/v1/admin/categories`: Admin category CRUD.
- `POST /api/v1/admin/categories`: Create category with tunable parameters.
- `PATCH /api/v1/admin/categories/{id}`: Update category tunables.
- `GET /api/v1/admin/settings`: View global tunables.
- `PATCH /api/v1/admin/settings`: Update global tunables.
- `GET /api/v1/admin/stats/overview`: Real-time system metrics.
- `GET /api/v1/admin/jobs`: Inspect background queue.
- `POST /api/v1/admin/jobs/{id}/retry`: Retry failed/dead-letter job.
- `GET /api/v1/admin/audit-log`: Immutable security and moderation audit log.
