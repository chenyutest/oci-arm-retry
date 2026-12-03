import datetime
import sys
import time
import oci

# ─── Configuration ───────────────────────────────────────
INSTANCE_NAME = "arm-server"   # 要升级的已有实例名（避免在公开仓库写死 OCID）
TARGET_OCPUS = 4.0             # 目标 OCPU
TARGET_MEMORY_IN_GBS = 24.0    # 目标内存 (GB)
RETRY_INTERVAL = 45            # 重试间隔（秒）
# ────────────────────────────────────────────────────────

config = oci.config.from_file()
COMPARTMENT_ID = config["tenancy"]


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def find_instance_id(compute):
    instances = compute.list_instances(
        COMPARTMENT_ID,
        display_name=INSTANCE_NAME,
        retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
    ).data
    active = [i for i in instances if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    if not active:
        raise SystemExit(f"Instance '{INSTANCE_NAME}' not found in compartment.")
    return active[0].id


def main():
    compute = oci.core.ComputeClient(config)
    no_retry = oci.retry.NoneRetryStrategy()

    instance_id = find_instance_id(compute)
    print(f"[{now_str()}] Found instance '{INSTANCE_NAME}' -> targeting {TARGET_OCPUS}C / {TARGET_MEMORY_IN_GBS}G")

    attempt = 0
    while True:
        try:
            inst = compute.get_instance(instance_id, retry_strategy=no_retry).data
            state = inst.lifecycle_state
            ocpus = inst.shape_config.ocpus
            mem = inst.shape_config.memory_in_gbs

            if ocpus >= TARGET_OCPUS and mem >= TARGET_MEMORY_IN_GBS:
                if state in ("RUNNING", "STOPPED"):
                    print(f"[{now_str()}] ✅ Upgrade complete! Spec: {ocpus}C/{mem}G, State: {state}")
                    sys.exit(0)
                print(f"[{now_str()}] ⏳ Spec already {ocpus}C/{mem}G, waiting for stable state ({state})...")
                time.sleep(15)
                continue

            if state not in ("RUNNING", "STOPPED"):
                print(f"[{now_str()}] ⏳ Instance transitioning ({state}), re-checking in 15s...")
                time.sleep(15)
                continue

            attempt += 1
            print(f"[{now_str()}] Attempt #{attempt}: {ocpus}C/{mem}G -> {TARGET_OCPUS}C/{TARGET_MEMORY_IN_GBS}G (state: {state})")

            compute.update_instance(
                instance_id=instance_id,
                update_instance_details=oci.core.models.UpdateInstanceDetails(
                    shape="VM.Standard.A1.Flex",
                    shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                        ocpus=TARGET_OCPUS,
                        memory_in_gbs=TARGET_MEMORY_IN_GBS,
                    ),
                ),
                retry_strategy=no_retry,
            )
            print(f"[{now_str()}] 🎉 Upgrade request accepted! Waiting 20s to verify...")
            time.sleep(20)

        except oci.exceptions.ServiceError as e:
            code = str(e.code)
            if e.status == 429 or "TooManyRequests" in code:
                print(f"[{now_str()}] ⚠️ Rate limited (429), sleeping 120s...")
                time.sleep(120)
            elif "LimitExceeded" in code or e.status in (401, 404):
                print(f"[{now_str()}] ❌ Fatal API error ({e.status} {code}): {e.message}")
                sys.exit(1)
            else:
                print(f"[{now_str()}] ❌ {e.message} — retrying in {RETRY_INTERVAL}s...")
                time.sleep(RETRY_INTERVAL)
        except Exception as e:
            print(f"[{now_str()}] ⚠️ Transient error ({type(e).__name__}: {e}), retrying in {RETRY_INTERVAL}s...")
            time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    main()
