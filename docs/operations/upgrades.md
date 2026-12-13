# Upgrades and releases

Releases follow [semantic versioning](https://semver.org): `MAJOR.MINOR.PATCH`. A minor
or patch release never needs manual data changes; a major release says what it needs
in the changelog.

Every release publishes:

- images `ghcr.io/chaitanyashahare/llm-finops/{control-plane,gateway-edge,web}:<version>`, signed
  with Sigstore cosign (keyless) and with an SPDX SBOM attested;
- the Helm chart `oci://ghcr.io/chaitanyashahare/charts/llm-finops:<version>`;
- a GitHub release with the SBOMs.

## Upgrading (Compose)

1. Read `CHANGELOG.md` for every version between yours and the target.
2. Take a [backup](backup-restore.md).
3. `git checkout v<version>` and `docker compose up -d --build`. The `migrate` service
   applies new migrations before the control plane starts.

Migrations only move forward. To go back, restore the backup taken before the upgrade.

## Upgrading (Helm)

`helm upgrade` runs migrations in a pre-upgrade hook Job. If the Job fails, the release
is not changed; read the Job's logs.
