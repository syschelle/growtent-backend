# GrowTent Backend v0.423

## Irrigation notification expiry and retry protection

- Stop delivering irrigation notifications 60 minutes after the original event, or after receipt if its time is unknown. A future controller timestamp cannot extend the lifetime beyond receipt plus 60 minutes.
- Allow one initial send and at most ten retries, within the same 60-minute window.
- Persist discarded notifications with timestamp and reason (`expired` or `retry_limit`). Never replay discarded or successfully sent entries during normal restart recovery.
- Automatically migrate existing outbox entries using the durable event journal. Legacy non-event notices with unknown age are expired conservatively.
- Preserve irrigation events, deduplication keys, and the original event timestamp in notifications. No controller firmware update required.
- Preserve v0.422 heap notification settings and optional DNS configuration.

Delivery remains at-least-once if the provider accepts a request but its response or the database commit is lost.
