# CloudThrum

A native graphical cloud synchronization manager for
Googlebooks and desktop Linux.

CloudThrum initially uses the abraunegg OneDrive client
as its synchronization backend.

## Project objectives

- Reliable graphical synchronization management.
- Selective synchronization and offline accessibility.
- Safe configuration changes and deletion recovery.
- Independent account profiles.
- Clear synchronization status and diagnostics.
- Native Googlebook and desktop Linux integration.

## Development status

Pre-alpha. The G1-G2 prototype has passed initial
physical Googlebook acceptance.

The historical prototype is preserved under
`qualification/g1-g2/`.

CloudThrum is not yet qualified for general production use.

## Security

Never commit credentials, authentication tokens,
synchronization databases, personal documents,
school records, or unsanitized account logs.

Automated tests must use isolated synthetic fixtures.

## License

CloudThrum is licensed under GPL-3.0-only.
See LICENSE for the complete license text.

Third-party dependencies retain their respective
licenses. Packaged distribution remains subject
to dependency licensing review.
