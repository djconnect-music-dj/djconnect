# DJConnect Persistence Platform

The persistence platform owns database opening, schema lifecycle, migrations,
integrity validation and transaction boundaries. It is the only component that
may create SQLite connections or resolve the private `.storage/djconnect.sqlite3`
location. Repositories may use the platform transaction boundary but never
receive a raw connection or database path.

SQLite uses WAL for concurrent readers with short serialized writes,
foreign-key enforcement, a bounded busy timeout and `synchronous=NORMAL`.
The database remains an internal backup artifact: a consistent backup must
coordinate WAL/checkpoint state; product export is never a copied database file.

Migration definitions are immutable, ordered and identity-checked. Bootstrap
creates an empty database from the consolidated v27 schema in one transaction,
including seed rows and the identities of the included migrations. Each identity
has the baseline installation time. Versioned databases apply only outstanding
forward migrations. Version 27 indexes playback observations by owner, then by
descending observation time and entry ID for recent-history lookups. Both paths validate migration history and schema shape before
reporting readiness. A nonempty unversioned database requires investigation. The current schema provides the canonical foundation for persistent
Session lifecycle metadata and historical DJMoment projections. Profile, Music
DNA and Ask DJ History remain in their existing canonical Home Assistant Store
aggregates until a separately approved, lossless server migration moves them.
