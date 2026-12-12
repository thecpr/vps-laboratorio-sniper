#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A single launch attempt for vps-laboratorio (VM.Standard.A1.Flex).

Designed for GitHub Actions:
  - One creation call per run (the workflow sets the pace).
  - No internal SDK retries (NoneRetryStrategy): an "Out of host capacity"
    or a 429 returns immediately and the workflow decides what to do.
  - Rotates the AD by run number, always with 2 OCPU / 12 GB.
  - If the instance already exists, it does not launch another and notifies
    the workflow.

Markers printed (the workflow greps for them; keep these in Spanish):
  INSTANCE_EXISTS  an instance with that name already exists
  SIN_CAPACIDAD    OCI has no free slot in that AD (500 InternalError)
  RATE_LIMITED     429 TooManyRequests (OCI throttling, not a failure)
  TRANSIENT        5xx or network error: can retry later
  ACEPTADA         instance created
"""

import base64
import json
import os
import sys

import oci

TENANCY = os.environ["OCI_TENANCY_OCID"]
# If the VCN is in a child compartment, define OCI_COMPARTMENT_OCID.
COMPARTMENT = os.environ.get("OCI_COMPARTMENT_OCID", TENANCY)
REGION = os.environ.get("OCI_REGION", "eu-frankfurt-1")
SUBNET = os.environ["OCI_SUBNET_OCID"]
IMAGE = os.environ["OCI_IMAGE_OCID"]
ADS = [a.strip() for a in os.environ["OCI_ADS"].split(",") if a.strip()]
NAME = os.environ.get("INSTANCE_NAME", "vps-laboratorio")
# Only allowed plan: 2 OCPU / 12 GB (fixed 6 GB of memory per OCPU).
SHAPES = [
    tuple(float(v) for v in item.split(":"))
    for item in os.environ.get("OCI_SHAPES", "2:12").split(",") if item.strip()
]


def summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s=%s\n" % (name, value))


def fail(message, code=1):
    print(message)
    summary("**Error:** " + message)
    return code


def write_key():
    raw = base64.b64decode(os.environ["OCI_API_KEY_B64"]).decode("utf-8")
    base = os.environ.get("RUNNER_TEMP") or os.environ.get("TEMP") or "/tmp"
    path = os.path.join(base, "oci_api_key.pem")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(raw)
    os.chmod(path, 0o600)
    return path


def request_id(exc):
    try:
        return (exc.headers or {}).get("opc-request-id", "")
    except Exception:
        return ""


def log_service_error(exc):
    """Print the OCI error verbatim (to help diagnose)."""
    print(
        "ERROR_OCI status=%s code=%s opc-request-id=%s message=%s"
        % (exc.status, exc.code, request_id(exc), exc.message)
    )


def main():
    cfg = {
        "user": os.environ["OCI_USER_OCID"],
        "fingerprint": os.environ["OCI_FINGERPRINT"],
        "tenancy": TENANCY,
        "region": REGION,
        "key_file": write_key(),
    }
    passphrase = os.environ.get("OCI_KEY_PASSPHRASE")
    if passphrase:
        cfg["pass_phrase"] = passphrase

    with open("infra/ssh_key.pub", encoding="utf-8") as fh:
        ssh_key = fh.read().strip()
    with open("infra/cloud-init.yaml", "rb") as fh:
        user_data = base64.b64encode(fh.read()).decode("ascii")

    # No SDK retries: the workflow controls pacing and backoff, sees every
    # response, and can stop the whole cycle.
    compute = oci.core.ComputeClient(cfg, retry_strategy=oci.retry.NoneRetryStrategy())

    try:
        instances = compute.list_instances(
            compartment_id=COMPARTMENT, display_name=NAME
        ).data
    except oci.exceptions.ServiceError as exc:
        log_service_error(exc)
        if exc.status == 429 or "toomanyrequests" in (exc.code or "").lower():
            print("RATE_LIMITED list status=429")
            summary("Rate limit (429) while listing instances. Next cycle.")
            return 0
        if exc.status >= 500:
            print("TRANSIENT list status=%s" % exc.status)
            summary("OCI returned %s while listing instances. Next cycle." % exc.status)
            return 0
        return fail("Could not list instances: %s %s" % (exc.status, exc.message))
    except oci.exceptions.RequestException as exc:
        print("TRANSIENT network: %s" % exc)
        summary("Network error talking to OCI. Next cycle.")
        return 0

    alive = [
        i for i in instances
        if i.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]
    if alive:
        inst = alive[0]
        print("INSTANCE_EXISTS %s state=%s" % (inst.id, inst.lifecycle_state))
        summary(
            "`%s` already exists: `%s` in state **%s**. Not launching another."
            % (NAME, inst.id, inst.lifecycle_state)
        )
        # Prevent the workflow from chaining endless runs.
        output("exists", "true")
        return 0

    run_number = int(os.environ.get("GITHUB_RUN_NUMBER", "0"))
    # Cycle: large combinations in the 3 ADs first, then smaller ones.
    slot = run_number % (len(ADS) * len(SHAPES))
    ad = ADS[slot % len(ADS)]
    selected_ocpus, selected_memory = SHAPES[slot // len(ADS)]

    details = oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=COMPARTMENT,
        display_name=NAME,
        shape="VM.Standard.A1.Flex",
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=selected_ocpus, memory_in_gbs=selected_memory
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image", image_id=IMAGE
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=SUBNET,
            display_name=NAME,
            hostname_label=NAME,
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": ssh_key, "user_data": user_data},
    )

    print("ATTEMPT ad=%s ocpus=%s mem=%s run=%s"
          % (ad, selected_ocpus, selected_memory, run_number))
    try:
        instance = compute.launch_instance(details).data
    except oci.exceptions.ServiceError as exc:
        log_service_error(exc)
        low = ("%s %s" % (exc.code or "", exc.message or "")).lower()
        if "out of host capacity" in low or "outofhostcapacity" in low:
            print("SIN_CAPACIDAD %s" % ad)
            summary("No capacity in `%s` with %s OCPU / %s GB (run %s). Next cycle."
                    % (ad, selected_ocpus, selected_memory, run_number))
            return 0
        if exc.status == 429 or "toomanyrequests" in low:
            print("RATE_LIMITED %s status=429" % ad)
            summary("Rate limit (429) in `%s`. Next cycle with more delay." % ad)
            return 0
        if exc.status >= 500:
            print("TRANSIENT %s status=%s" % (ad, exc.status))
            summary("OCI returned %s in `%s`. Next cycle." % (exc.status, ad))
            return 0
        if "limitexceeded" in low or "quota" in low:
            return fail("Quota limit: " + str(exc.message))
        return fail("Launch failed: %s %s %s"
                    % (exc.status, exc.code, exc.message))
    except oci.exceptions.RequestException as exc:
        print("TRANSIENT network: %s" % exc)
        summary("Network error talking to OCI. Next cycle.")
        return 0

    # OCI may round memory in Always Free; we store what was actually created.
    shape_cfg = instance.shape_config
    actual_ocpus = float(getattr(shape_cfg, "ocpus", selected_ocpus))
    actual_memory = float(getattr(shape_cfg, "memory_in_gbs", selected_memory))
    print("ACEPTADA %s state=%s shape=%s OCPU / %s GB"
          % (instance.id, instance.lifecycle_state, actual_ocpus, actual_memory))
    summary(
        "**Instance created:** `%s` in `%s`. Waiting for RUNNING..."
        % (instance.id, ad)
    )

    try:
        oci.wait_until(
            compute,
            compute.get_instance,
            instance.id,
            "lifecycle_state",
            "RUNNING",
            max_interval_seconds=10,
            max_wait_seconds=420,
        )
    except oci.exceptions.MaximumWaitTimeExceeded:
        summary(
            "Instance `%s` did not reach RUNNING within 7 minutes. Check the console."
            % instance.id
        )
        return 0

    vnet = oci.core.VirtualNetworkClient(cfg)
    attachments = compute.list_vnic_attachments(
        compartment_id=TENANCY, instance_id=instance.id
    ).data
    public_ip = None
    private_ip = None
    for att in attachments:
        vnic = vnet.get_vnic(att.vnic_id).data
        public_ip = vnic.public_ip or public_ip
        private_ip = vnic.private_ip or private_ip

    result = {
        "instance_id": instance.id,
        "availability_domain": ad,
        "shape": "VM.Standard.A1.Flex",
        "ocpus": actual_ocpus,
        "memory_gb": actual_memory,
        "public_ip": public_ip,
        "private_ip": private_ip,
        "state": "RUNNING",
    }
    with open("instance.json", "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, ensure_ascii=False)

    print("READY " + json.dumps(result, ensure_ascii=False))
    output("created", "true")
    output("instance_id", instance.id)
    output("public_ip", public_ip or "")
    output("shape", "%s OCPU / %s GB" % (actual_ocpus, actual_memory))
    summary(
        "\n".join(
            [
                "### Instance created",
                "",
                "- **OCID:** `%s`" % instance.id,
                "- **AD:** `%s`" % ad,
                "- **Shape:** `VM.Standard.A1.Flex` with %s OCPU / %s GB" % (actual_ocpus, actual_memory),
                "- **Public IP:** `%s`" % public_ip,
                "- **Private IP:** `%s`" % private_ip,
                "",
                "Import into Terraform from your PC:",
                "",
                "```powershell",
                "terraform import oci_core_instance.vps_laboratorio %s" % instance.id,
                "```",
            ]
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
