# Disposable direct updater consumer

`../.github/scripts/direct_updater_consumer.py` is a test-only driver pinned to
the completed producer run `47512625271`, attempt `1`, commit
`a1507815c03b3a5ac230db2ec2959b11f70925e6`. It accepts only the reviewed
Actions run/job snapshot and three exact artifact IDs, names, expiry dates,
sizes, ZIP digests, and run/SHA associations in
`tests/fixtures/producer-consumer-a150781.json`. It verifies each downloaded ZIP
and candidate-internal SHA links before exposing a fixed stage ID. ZIP members
are bounded and cannot contain paths, symlinks, duplicates, or extra files.

Fetch run/jobs and artifacts with an already authorized read-only GitHub
connector, preserving the returned IDs and bytes. Do not use a current consumer
run as its own producer evidence. Then run the preflight with the three ZIPs:

```sh
.venv/bin/python .github/scripts/direct_updater_consumer.py \
  --evidence tests/fixtures/producer-consumer-a150781.json \
  --offline-bundle-zip /path/to/offline-candidate.zip \
  --updater-runtime-zip /path/to/updater-runtime.zip \
  --candidate-metadata-zip /path/to/candidate-metadata.zip
```

Preflight prints `inputs_verified` and never starts an update. The optional
`--apply --scenario success` or `--apply --scenario forced_rollback` mode is
restricted to a disposable GitHub-hosted Ubuntu runner and invokes only the
fixed installed executable
`/opt/jarvis-core-updater/releases/<sha>/.venv/bin/jarvis-core-update --apply`
with the pinned stage ID. Run both cases on separate clean disposable runners.
Each needs its own owner-signed approval/stage, replay ledger, exact root-owned
operator config and trust key, isolated temporary units/database, and the
normal verifier's Actions:read credential. The rollback runner must be
preconfigured to produce the expected health failure through its disposable
target fixture. The updater still independently verifies the signature, CI
run, maintenance fence, rollback and outbox. The driver does not bypass or
modify those controls.

The three artifact ZIP digests observed through the GitHub connector are:

| Artifact | ID | ZIP SHA-256 |
| --- | ---: | --- |
| Offline candidate | 15929418807 | `557b3232531bd5a56de012e0e6763fad03de45474948c15f6ff56e073624d9ff` |
| Updater runtime | 15929631651 | `0bf373ec8ebd0a08248b57123ee70ecb547d10b698dc7d4cb6efa57f90a79378` |
| Candidate metadata | 15930095699 | `ca91841e676bb152d63a1410f1e09ebe225347d46b822549856964770b0eebb6` |

The completed run/job and artifact snapshot here is an independently observed,
fixed test input. The candidate's own manifest/evidence still says CI
`unknown`; that declaration is not promoted to verified success. The fixture
does not give the production CLI connector-snapshot mode. It does not fetch
GitHub itself, mint tokens, create/sign an owner approval, stage the release,
or start services. `update.terminal` is produced by the real apply adapter and
read by the running Core runtime; this standalone driver does not provision
that runtime/subscription and therefore cannot claim terminal delivery. The
first direct `--apply` attempt in this Cloud workspace was rejected by the
installed CLI because apply requires root. The canonical hosted consumer is
also blocked until a separately authorized Actions:read credential and
disposable owner-signed stage are provisioned. No permissions or credentials
were changed for this check.
