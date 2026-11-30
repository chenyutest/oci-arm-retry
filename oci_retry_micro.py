import datetime
import os
import time
import oci

# ─── Configuration ───────────────────────────────────────
INSTANCE_NAME = "arm-server"   # 你现有 ARM 实例的名称（原脚本默认就是 "arm-server"）
TARGET_OCPUS = 4               # 目标核数（也可先改成 3 阶梯升配）
TARGET_MEMORY_IN_GBS = 24      # 目标内存 GB（也可先改成 18 阶梯升配）
RETRY_INTERVAL = 90            # 重试间隔（秒）
# ────────────────────────────────────────────────────────


def load_oci_config():
    """
    优先直接读取 GitHub Actions / 系统环境变量；
    如果未直接注入到当前进程，则回退读取 ~/.oci/config（原仓库 workflow 默认方式）。
    """
    env_keys = ("OCI_USER", "OCI_FINGERPRINT", "OCI_TENANCY", "OCI_REGION", "OCI_PRIVATE_KEY")
    if all(os.environ.get(k) for k in env_keys):
        private_key = os.environ["OCI_PRIVATE_KEY"]
        # 兼容单行转义换行符的写法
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
    """自动查找现有的 VM.Standard.A1.Flex 实例，避免在公开仓库里写死 OCID。"""
    retry = oci.retry.DEFAULT_RETRY_STRATEGY

    # 如果单独设置了 OCI_INSTANCE_ID 环境变量，优先精确查找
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

    # 优先匹配 INSTANCE_NAME
    for inst in arm_instances:
        if inst.display_name == INSTANCE_NAME:
            return inst

    # 如果只有一台 ARM 实例，直接选中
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
    print(f"Found instance: {instance.display_name}")
    print(f"  State  : {instance.lifecycle_state}")
    print(f"  Current: {cur_ocpus:g} OCPU / {cur_mem:g} GB RAM")
    print(f"  Target : {TARGET_OCPUS} OCPU / {TARGET_MEMORY_IN_GBS} GB RAM")

    if cur_ocpus >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_IN_GBS:
        print("✅ 实例当前配置已达到目标规格，无需升配！")
        return

    update_details = oci.core.models.UpdateInstanceDetails(
        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
            ocpus=TARGET_OCPUS,
            memory_in_gbs=TARGET_MEMORY_IN_GBS,
        )
    )

    attempt = 0
    while True:
        attempt += 1
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"\n[{now}] Attempt #{attempt} to upgrade "
            f"{instance.display_name} -> {TARGET_OCPUS} OCPU / {TARGET_MEMORY_IN_GBS} GB..."
        )

        try:
            updated = compute.update_instance(
                instance_id=instance.id,
                update_instance_details=update_details,
            ).data
            print("\n✅ Success! 升配请求已受理，实例将自动重启并生效。")
            print(f"   Name : {updated.display_name}")
            print(f"   State: {updated.lifecycle_state}")
            break
        except oci.exceptions.ServiceError as e:
            code = getattr(e, "code", "") or ""
            msg = str(e.message)

            if "capacity" in msg.lower() or "capacity" in code.lower():
                print("❌ Out of host capacity，继续重试...")
            elif e.status in (429, 409, 500, 502, 503, 504):
                print(f"⚠️ 暂时性错误 ({e.status} {code}): {msg}，继续重试...")
            elif code == "LimitExceeded":
                raise SystemExit(
                    f"🛑 配额不足 (LimitExceeded): {msg}\n"
                    "说明当前账号额度不支持升配到目标规格（2026-06-15 起纯免费账号上限为 2 OCPU / 12 GB），已停止接力。"
                )
            else:
                raise SystemExit(f"🛑 致命 API 错误 ({e.status} {code}): {msg}")
        except Exception as e:
            print(f"⚠️ 网络超时或临时异常，继续重试... ({type(e).__name__}: {e})")

        time.sleep(RETRY_INTERVAL)


if __name__ == "__main__":
    main()
