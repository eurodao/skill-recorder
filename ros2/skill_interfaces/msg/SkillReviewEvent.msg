# Skill review event consumed by the FIWARE bridge.
# Unique event ID, unchanged on retransmission.
string event_id
# imported / submitted / edited / approved / needs_revision / rejected /
# reopened / played / confirmed / counted / withdrawn
string event_type
# Event timestamp in UTC, for example 2026-09-03T12:34:56Z (ISO 8601).
string occurred_at
string skill_id
string version
# Empty when no task class was recorded.
string task_class
# draft / in_review / approved / rejected
string from_status
# draft / in_review / approved / rejected
string to_status
# Reviewer ID.
string actor
# Includes the sha256: prefix.
string content_hash
uint64 unresolved_comments
