"""The fleet: every machine a full run can be placed on, and its policy.

Layers, with dependencies pointing down this list only (docs/architecture/fleet.md,
"Layers"):

    cli.py                   the `cassini fleet` commands; renders text or JSON
    placement.py             `cassini run`'s placement: list, refuse, reserve,
                             stamp, grow and wait, through ports (cassini-2i57.11)
    service.py               the choice of a machine for a run on one snapshot
    reconcile.py, bake.py,   the application services: observe, create,
    sweep.py                 delete, bake, and sweep, acting only through the
                             ports
    inventory.py             the read side: list every pool, read every machine
    context.py               the composition root: one FleetContext per command,
                             the configuration and every adapter chosen once
                             (cassini-2i57.5)
    domain.py, policy.py     the vocabulary and the verdicts over one snapshot,
                             with no I/O: domain.py the types and the words,
                             policy.py the rules (standard library only;
                             domain.py builds policy's facts and imports it)
    ports.py                 Protocols for the outside world
    adapters                 config.py, credentials.py, cloudinit.py, probe.py,
                             archive.py, sshconfig.py, fake.py (built by
                             context.py alone), hetzner.py (the only module that
                             may import `hcloud`), aws.py (`boto3`, `botocore`)

Code outside this package imports `cassini.fleet.cli`, `cassini.fleet.service`
or `cassini.fleet.placement` and nothing else (FLEET_FACADES).
tests/test_import_boundaries.py enforces these rules, because the
daemon-boundary epic (cassini-ry7g) exists to undo exactly the spread they
prevent.
"""
