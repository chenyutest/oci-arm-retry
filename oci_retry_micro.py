import datetime
import os
import time
import oci

# ─── Configuration ───────────────────────────────────────
INSTANCE_NAME = "arm-server"   # 你现有 ARM 实例的名称
TARGET_OCPUS = 4               # 目标核数（也可改成 4）
TARGET_MEMORY_IN_GBS = 24      # 目标内存 GB（也可改成 24）
RETRY_INTERVAL = 90            # 每轮重试间隔（秒）
FD_SWITCH_DELAY = 5            # 同一轮内切换容错域的间隔（秒）
ALL_FAULT_DOMAINS = ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3"]
# ────────────────────────────────────────────────────────


def load_oci_config():
    env_keys = ("OCI_USER", "OCI_FINGERPRINT", "OCI_TENANCY", "OCI_REGION", "OCI_PRIVATE_KEY")
    if all(os.environ.get(k) for k in env_keys):
        private_key = os.environ["OCI_PRIVATE_KEY"]
        if "\\n" in private_key and "\n" not in private_key:
            private_key = private_key.replace("\\n", "\n")
        cfg = {
            "user": os.environ["OCI_USER"].strip(),
            "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
            "tenancy": os.environ["OCI_TENANCY"].strip(),
            "region": os.environ["OCI_REGION"].strip(),
            "key_content": private_key,
        }
        oci.config.validate_config(cfg)
        print("Loaded OCI config from environment variables.")
        return cfg

    cfg = oci.config.from_file()
    print("Loaded OCI config from ~/.oci/config.")
    return cfg


def find_target_instance(compute, compartment_id):
    retry = oci.retry.DEFAULT_RETRY_STRATEGY
    env_instance_id = os.environ.get("OCI_INSTANCE_ID", "").strip()
    if env_instance_id:
        return compute.get_instance(env_instance_id, retry_strategy=retry).data

    instances = compute.list_instances(compartment_id, retry_strategy=retry).data
    arm_instances = [
        inst for inst in instances
        if inst.shape == "VM.Standard.A1.Flex"
        and inst.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]

    if not arm_instances:
        raise SystemExit("未找到运行中或已停止的 VM.Standard.A1.Flex 实例，请检查区域或实例状态。")

    for inst in arm_instances:
        if inst.display_name == INSTANCE_NAME:
            return inst

    if len(arm_instances) == 1:
        return arm_instances[0]

    names = ", ".join(f"{i.display_name} ({i.lifecycle_state})" for i in arm_instances)
    raise SystemExit(
        f"找到多台 ARM 实例但均不叫 '{INSTANCE_NAME}'：{names}。"
        "请修改脚本顶部的 INSTANCE_NAME，或设置 OCI_INSTANCE_ID 环境变量。"
    )


def main():
    config = load_oci_config()
    compartment_id = config["tenancy"]
    compute = oci.core.ComputeClient(config)

    print("Looking up existing ARM instance...")
    instance = find_target_instance(compute, compartment_id)

    cur_ocpus = instance.shape_config.ocpus
    cur_mem = instance.shape_config.memory_in_gbs
    cur_fd = instance.fault_domain
    print(f"Found instance: {instance.display_name}")
    print(f"  State       : {instance.lifecycle_state}")
    print(f"  Fault Domain: {cur_fd}")
    print(f"  Current     : {cur_ocpus:g} OCPU / {cur_mem:g} GB RAM")
    print(f"  Target      : {TARGET_OCPUS} OCPU / {TARGET_MEMORY_IN_GBS} GB RAM")

    if cur_ocpus >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_IN_GBS:
        print("✅ 实例当前配置已达到目标规格，无需升配！")
        return

    # 优先尝试当前容错域，再依次尝试另外两个容错域
    fd_order = ([cur_fd] if cur_fd else []) + [fd for fd in ALL_FAULT_DOMAINS if fd != cur_fd]
    allow_cross_fd = True

    attempt = 0
    while True:
        attempt += 1
        target_fds = fd_order if allow_cross_fd else ([cur_fd] if cur_fd else [None])
        succeeded = False

        for idx, fd in enumerate(target_fds):
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            is_cross_fd = bool(fd and fd != cur_fd)
            fd_label = fd or "default"
            print(
                f"\n[{now}] Attempt #{attempt} ({fd_label}) to upgrade "
                f"{instance.display_name} -> {TARGET_OCPUS} OCPU / {TARGET_MEMORY_IN_GBS} GB..."
            )

            shape_cfg = oci.core.models.UpdateInstanceShapeConfigDetails(
                ocpus=TARGET_OCPUS,
                memory_in_gbs=TARGET_MEMORY_IN_GBS,
            )
            if is_cross_fd:
                update_details = oci.core.models.UpdateInstanceDetails(
                    fault_domain=fd,
                    shape_config=shape_cfg,
                )
            else:
                update_details = oci.core.models.UpdateInstanceDetails(
                    shape_config=shape_cfg,
                )

            try:
                updated = compute.update_instance(
                    instance_id=instance.id,
                    update_instance_details=update_details,
                ).data
                print("\n✅ Success! 升配请求已受理，实例将自动重启并生效。")
                print(f"   Name        : {updated.display_name}")
                print(f"   Fault Domain: {updated.fault_domain}")
                print(f"   State       : {updated.lifecycle_state}")
                succeeded = True
                break
            except oci.exceptions.ServiceError as e:
                code = getattr(e, "code", "") or ""
                msg = str(e.message)

                if "capacity" in msg.lower() or "capacity" in code.lower():
                    print(f"❌ [{fd_label}] Out of host capacity，继续...")
                elif is_cross_fd and e.status == 400:
                    print(f"ℹ️ API 不支持单次同时切换容错域和升配 ({code}: {msg})，后续仅重试当前容错域 {cur_fd}。")
                    allow_cross_fd = False
                    break
                elif e.status in (429, 409, 500, 502, 503, 504):
                    print(f"⚠️ 暂时性错误 ({e.status} {code}): {msg}，继续重试...")
                elif code == "LimitExceeded":
                    raise SystemExit(f"🛑 配额不足 (LimitExceeded): {msg}")
                else:
                    raise SystemExit(f"🛑 致命 API 错误 ({e.status} {code}): {msg}")
            except Exception as e:
                print(f"⚠️ 网络超时或临时异常，继续重试... ({type(e).__name__}: {e})")

            if idx < len(target_fds) - 1:
                time.sleep(FD_SWITCH_DELAY)

        if succeeded:
            break

        time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    main()
